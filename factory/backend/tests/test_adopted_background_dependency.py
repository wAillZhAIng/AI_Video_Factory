"""Human adoption -> original background batch recovery; isolated CPU fixtures.

No model, provider, browser, production database or real generation is invoked.
"""
import copy
import hashlib
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException

from app.domain import find
from test_real_review import ReviewFixture


class AdoptedBackgroundDependencyTests(ReviewFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.prepare('person');self.person=self.verified_person();self.task_id='unit-task'
        self.repository.execution_disabled = Mock(return_value=False)
        self.production.registry.read_path=lambda value:Path(value)
        self.production.launch=AsyncMock()
        self.production.ai_repair_handler=AsyncMock(side_effect=AssertionError('old AI must not run'))
        self.production._ai_cutout_repair_plan=Mock(side_effect=AssertionError('old AI diagnostic must not mask the background wait'))
        self.production._external_authorization=Mock(return_value={'ready':True})
        self.production._repair_rpa_dependency=AsyncMock(return_value=None)
        self.production._future_background_dependency_checks=AsyncMock(return_value=[])
        source=next(a for a in self.repository.state()['assets']if a['type']=='source')
        def seed(state):
            person=find(state,'assets',self.person['id']);person.update(status='approved')
            person['legacy_reference']['source_asset_id']=source['id']
            task=find(state,'tasks',self.task_id);task.update(status='WAITING_MANUAL',current_stage='background')
            task['context']['ai_cutout_jobs']=[{'run_id':'old-ai','status':'FAILED','provider':'local',
                'source_asset_id':source['id'],'source_sha256':source['sha256'],
                'error_code':'AI_COMPONENT_ROLE_CAPABILITY_UNVERIFIED'}]
            task['context']['production'].update(batch_id='original-batch',automatic=True,
                waiting={'reason':'DEPENDENCY_NOT_READY','stage':'background','prompt_id':'prompt-01'},
                manual_person_review={'mode':'HUMAN_PERSON_ACCEPTANCE','review_id':'unit-review-v1',
                    'person_asset_id':person['id'],'person_sha256':person['sha256'],
                    'alpha_sha256':person['legacy_reference']['alpha_sha256'],
                    'manifest_sha256':person['legacy_reference']['manifest_sha256'],
                    'source_asset_id':source['id'],'source_sha256':source['sha256']})
            find(state,'reviews','unit-review-v1').update(status='approved')
            state['audits'].append({'task_id':self.task_id,'action':'review.approve','entity_id':'unit-review-v1'})
            state['settings']['production_policy'].update(auto_advance=True,auto_resume=True)
            state['runs']=[{'id':'old-ai','task_id':self.task_id,'stage':'cutout','provider':'FactoryAICutout','status':'failed',
                'error_code':'AI_COMPONENT_ROLE_CAPABILITY_UNVERIFIED','created_at':'2026-01-01T00:00:00Z'},
                {'id':'saved-prompt-run','task_id':self.task_id,'stage':'prompt','provider':'LegacyPromptAdapter',
                 'status':'success','created_at':'2026-01-02T00:00:00Z'}]
            state['prompts']=[{'id':f'prompt-{n:02d}','task_id':self.task_id,'ordinal':n,'status':'READY',
                'processing_run_id':'saved-prompt-run','fingerprint':hashlib.sha256(str(n).encode()).hexdigest(),
                'prompt':f'UNIT_ONLY scene {n}','negative_prompt':'UNIT_ONLY negative','scene_type':'unit'}for n in range(1,21)]
            state['batches']=[{'id':'original-batch','status':'COMPLETED_WITH_ERRORS','task_ids':[self.task_id],
                'items':[{'task_id':self.task_id,'status':'WAITING_MANUAL','stage':'background'}],'active_task_id':None,'summary':{}},
                {'id':'paused-history','status':'PAUSED','task_ids':['history-task'],
                 'items':[{'task_id':'history-task','status':'QUEUED','stage':'collector'}],'summary':{'must':'stay untouched'}}]
        self.repository.mutate(seed)
        self.production.manual_compose=SimpleNamespace(pair=lambda task,asset_id:(
            find(self.repository.state(),'assets',asset_id),Path(self.person['storage_path']),
            Path(self.person['legacy_reference']['alpha_path']),{'frame_count':3,'fps':30}))
        media_probe = patch('app.integrations.production_service.probe_media', return_value={'frame_count':3,'fps':30})
        media_probe.start()
        self.addCleanup(media_probe.stop)
        self.ticket_patch=patch('app.integrations.production_service.unresolved_business_tickets',return_value=None)
        self.ticket_patch.start();self.addCleanup(self.ticket_patch.stop)

    def task(self):return find(self.repository.state(),'tasks',self.task_id)
    def plan(self):return self.production.repair_plan(self.task_id)

    async def test_bg01_one_click_reuses_original_batch_and_keeps_failed_ai_and_twenty_prompts(self):
        before=self.repository.state();plan=self.plan()
        self.assertEqual(plan['action'],'RESTORE_BACKGROUND_DEPENDENCY');self.assertTrue(plan['can_auto_repair'])
        self.assertEqual(plan['dependency_binding']['ordinal'],1)
        self.assertFalse(self.production._first_review_approved(self.task_id))
        result=await self.production.repair(self.task_id)
        self.assertTrue(result['accepted']);self.assertEqual(result['batch_id'],'original-batch')
        after=self.repository.state();production=self.task()['context']['production']
        self.assertEqual(after['batches'][1],before['batches'][1]);self.assertEqual(len(after['batches']),2)
        self.assertEqual(after['prompts'],before['prompts']);self.assertEqual(after['runs'],before['runs'])
        self.assertEqual(production['requested_prompt_id'],'prompt-01');self.assertEqual(production['requested_stage'],'background')
        self.assertEqual(production['background_dependency_recovery']['status'],'CONSUMED')
        self.assertEqual(self.task()['context']['ai_cutout_jobs'],before['tasks'][0]['context']['ai_cutout_jobs'])
        self.production.ai_repair_handler.assert_not_awaited();self.production._ai_cutout_repair_plan.assert_not_called()

    async def test_bg02_still_requires_first_composition_approval_for_current_mother(self):
        self.repository.mutate(lambda s:find(s,'tasks',self.task_id)['context']['production']['waiting'].update(prompt_id='prompt-02'))
        plan=self.plan();self.assertFalse(plan['can_auto_repair']);self.assertEqual(plan['error_code'],'FIRST_COMPOSITION_REVIEW_REQUIRED')
        self.production._first_review_approved=Mock(return_value=True)
        self.assertTrue(self.plan()['can_auto_repair'])
        self.production._first_review_approved.assert_called_once_with(self.task_id,find(self.repository.state(),'assets',self.person['id']))

    async def test_approval_audit_or_source_alpha_manifest_identity_missing_refuses_background_repair(self):
        baseline=self.repository.state()
        mutations=[lambda s:s.update(audits=[]),
            lambda s:find(s,'reviews','unit-review-v1').update(status='pending'),
            lambda s:find(s,'tasks',self.task_id)['context']['production']['manual_person_review'].update(mode='AI_PASS'),
            lambda s:find(s,'assets',self.person['id'])['legacy_reference'].update(alpha_sha256='0'*64),
            lambda s:find(s,'assets',self.person['id'])['legacy_reference'].update(manifest_sha256='0'*64),
            lambda s:find(s,'assets','unit-source').update(sha256='0'*64)]
        for mutate in mutations:
            self.repository.value=copy.deepcopy(baseline);self.repository.mutate(mutate)
            with self.subTest(mutation=mutate):
                result=await self.production.repair(self.task_id)
                self.assertFalse(result.get('accepted'));self.assertFalse(result['can_auto_repair'])
                self.assertEqual(self.repository.state()['batches'],baseline['batches'])
        self.production._repair_rpa_dependency.assert_not_awaited()

    async def test_changed_media_bytes_are_rehashed_before_original_batch_is_queued(self):
        Path(self.person['legacy_reference']['alpha_path']).write_bytes(b'UNIT_ONLY changed actual alpha')
        self.assertTrue(self.plan()['can_auto_repair'])  # Polling validates metadata; admission validates files.
        result=await self.production.repair(self.task_id)
        self.assertFalse(result.get('accepted'));self.assertEqual(result['error_code'],'MANUAL_PERSON_REVIEW_MEDIA_CHANGED')
        self.assertEqual(self.repository.state()['batches'][0]['status'],'COMPLETED_WITH_ERRORS')

    async def test_late_ready_probe_consumes_one_bound_intent_without_resending_or_waking_history(self):
        self.production._repair_rpa_dependency.return_value={'accepted':False,'status':'WAITING_MANUAL','error_code':'DEPENDENCY_NOT_READY'}
        before=self.repository.state();result=await self.production.repair(self.task_id)
        self.assertFalse(result['accepted']);self.assertTrue(result['automatic_resume_pending'])
        self.assertEqual(self.task()['context']['production']['background_dependency_recovery']['status'],'PENDING')
        await self.production._resume_pending_external_recoveries()
        after=self.repository.state();self.assertEqual(after['batches'][0]['status'],'QUEUED')
        self.assertEqual(after['batches'][1],before['batches'][1]);self.assertEqual(after['runs'],before['runs'])
        self.assertEqual(after['prompts'],before['prompts']);self.production.launch.assert_awaited_once_with('original-batch')
        await self.production._resume_pending_external_recoveries()
        self.production.launch.assert_awaited_once();self.production._repair_rpa_dependency.assert_awaited_once()
        self.production.ai_repair_handler.assert_not_awaited()

    async def test_explicit_chrome_recheck_is_bound_to_original_probe_and_batch(self):
        probe_id = 'c' * 32
        failure = {'chrome_window_missing':True, 'error_code':'RPA_PROBE_SYSTEM_PAGE_RETRY_EXHAUSTED',
                   'execution_id':probe_id, 'message':'等待 Chrome 固定对话'}
        self.production.settings.legacy_video_auto_root = self.production.settings.storage_root
        module = 'app.integrations.production_service.'
        with patch(module+'probe_status', return_value=failure), patch(module+'probe_matches_config', return_value=True):
            plan = self.production.repair_plan(self.task_id)
            self.assertEqual(plan['probe_recheck_of'], probe_id)
            with self.assertRaisesRegex(HTTPException, 'RPA_PROBE_RECHECK_PLAN_CHANGED'):
                await self.production.repair(self.task_id, expected_probe_recheck='d' * 32)
            result = await self.production.repair(self.task_id, expected_probe_recheck=probe_id)
        self.production._repair_rpa_dependency.assert_awaited_once_with(self.task_id, expected_probe_recheck=probe_id)
        self.assertEqual(result['batch_id'], 'original-batch')
        self.assertTrue(result['accepted'])

    async def test_pending_probe_or_changed_prompt_stays_waiting_without_generation(self):
        self.production._remember_background_dependency(self.task_id)
        self.production._future_background_dependency_checks.return_value=[{'name':'RPA','status':'WAITING_MANUAL'}]
        await self.production._resume_pending_external_recoveries();self.production.launch.assert_not_awaited()
        self.production._future_background_dependency_checks.return_value=[]
        self.repository.mutate(lambda s:find(s,'prompts','prompt-01').update(prompt='UNIT_ONLY changed after intent'))
        await self.production._resume_pending_external_recoveries();self.production.launch.assert_not_awaited()
        self.assertEqual(self.repository.state()['batches'][0]['status'],'COMPLETED_WITH_ERRORS')

    async def test_rpa_wait_refresh_retains_bg02_prompt_for_late_original_batch_resume(self):
        self.repository.mutate(lambda s:find(s,'tasks',self.task_id)['context']['production']['waiting'].update(prompt_id='prompt-02'))
        self.production._first_review_approved=Mock(return_value=True)
        async def still_waiting(task_id):
            self.production._wait(task_id,'DEPENDENCY_NOT_READY','background','UNIT_ONLY probe still pending')
            return {'accepted':False,'status':'WAITING_MANUAL','error_code':'DEPENDENCY_NOT_READY'}
        self.production._repair_rpa_dependency.side_effect=still_waiting
        result=await self.production.repair(self.task_id);self.assertFalse(result['accepted'])
        self.assertEqual(self.task()['context']['production']['waiting']['prompt_id'],'prompt-02')
        await self.production._resume_pending_external_recoveries()
        self.assertEqual(self.task()['context']['production']['requested_prompt_id'],'prompt-02')
        self.production.launch.assert_awaited_once_with('original-batch')

    async def test_current_pause_other_live_work_multi_task_batch_and_unknown_ticket_refuse(self):
        baseline=self.repository.state()
        mutations=[lambda s:find(s,'batches','original-batch').update(status='PAUSED'),
            lambda s:s['runs'].append({'id':'other-run','task_id':'other-task','status':'running','stage':'background'}),
            lambda s:find(s,'batches','original-batch')['task_ids'].append('history-task')]
        for mutate in mutations:
            self.repository.value=copy.deepcopy(baseline);self.repository.mutate(mutate)
            with self.subTest(mutation=mutate):
                result=await self.production.repair(self.task_id);self.assertFalse(result.get('accepted'))
                self.assertEqual(self.repository.state()['batches'][1],baseline['batches'][1])
        self.repository.value=copy.deepcopy(baseline)
        with patch('app.integrations.production_service.unresolved_business_tickets',return_value='RPA_PENDING'):
            self.assertFalse((await self.production.repair(self.task_id)).get('accepted'))
        self.production._repair_rpa_dependency.assert_not_awaited()

    async def test_unknown_cloud_outcome_remains_blocked_even_after_real_human_adoption(self):
        self.repository.mutate(lambda s:find(s,'tasks',self.task_id)['context'].update(ai_cleanup_resume_attempts=[{
            'run_id':'old-ai','source_sha256':self.task()['context']['production']['manual_person_review']['source_sha256'],
            'status':'OUTCOME_UNKNOWN','error_code':'VISION_TIMEOUT','review_identity':{'provider':'cloud'}}]))
        result=await self.production.repair(self.task_id)
        self.assertFalse(result.get('accepted'));self.production._repair_rpa_dependency.assert_not_awaited()

    async def test_new_dependency_wait_records_original_prompt_and_late_response_auto_resumes(self):
        def running(state):
            find(state,'tasks',self.task_id).update(status='RUNNING')
            find(state,'batches','original-batch').update(status='RUNNING')
            find(state,'batches','original-batch')['items'][0].update(status='RUNNING')
        self.repository.mutate(running)
        self.production.readiness.check=AsyncMock(return_value={'checks':[{'name':'RPA','status':'WAITING_MANUAL','message':'UNIT_ONLY late response'}]})
        self.production.event=AsyncMock()
        prompt=find(self.repository.state(),'prompts','prompt-01')
        result=await self.production._video_stage('original-batch',self.task_id,'background',{},prompt)
        self.assertEqual(result['status'],'WAITING_MANUAL')
        self.assertEqual(self.task()['context']['production']['background_dependency_recovery']['status'],'PENDING')
        self.repository.mutate(lambda s:find(s,'batches','original-batch').update(status='COMPLETED_WITH_ERRORS'))
        await self.production._resume_pending_external_recoveries()
        self.production.launch.assert_awaited_once_with('original-batch')
        self.production._repair_rpa_dependency.assert_not_awaited()


if __name__=='__main__':unittest.main()
