"""Source guard recovery keeps the consumed adoption and original batch."""
import copy
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.integrations.production_service import ProductionService
from test_runtime_adoption_canonical import CanonicalRuntimeAdoptionTests


class AdoptionSourceRecoveryTests(CanonicalRuntimeAdoptionTests):
    def setUp(self):
        super().setUp()
        self.task.update(status='FAILED', current_stage='background')
        self.task['context']['person_serial_queues'][0].update(status='ACTIVE',cursor=0)
        self.state['batches'][0].update(status='COMPLETED_WITH_ERRORS',active_task_id=None)
        self.state['batches'][0]['items'][0].update(status='FAILED',stage='background')
        self.state['errors']=[{'id':'source-error','task_id':'task-1','stage':'background',
            'code':'SAVED_SOURCE_NOT_VERIFIED','message':'UNKNOWN_EXTERNAL_REQUEST：不能以水印审核放行未确认外部请求'}]
        self.service=ProductionService.__new__(ProductionService)
        self.service.settings=SimpleNamespace(storage_root=self.root)

    def plan(self):
        return self.service._consumed_adoption_source_recovery_plan(self.state,self.task)

    def test_actual_canonical_plans_original_image_and_batch(self):
        plan=self.plan()
        self.assertEqual(plan['action'],'RESUME_ADOPTED_SOURCE_REVIEW')
        self.assertEqual((plan['batch_id'],plan['prompt_id'],plan['image_asset_id']),('batch','prompt-9','adopted'))
        self.assertTrue(plan['can_auto_repair'])
        self.assertEqual(self.state['runs'][0]['error_code'],'UNKNOWN_EXTERNAL_REQUEST')

    def test_changed_proof_extra_unknown_or_spent_error_do_not_requeue(self):
        original=copy.deepcopy(self.state)
        mutations=(
            lambda s:s['tasks'][0]['context']['production']['existing_background_adoption'].update(status='PENDING_CAPTURE'),
            lambda s:s['reviews'][0].update(status='rejected'),
            lambda s:s['runs'].append(dict(s['runs'][0],id='other-unknown')),
            lambda s:s['tasks'][0]['context']['production'].update(source_review_adoption_retries=[{'error_id':'source-error'}]),
            lambda s:s['batches'][0].update(status='PAUSED'),
            lambda s:s['batches'].append({'id':'paused-other-batch','task_ids':['task-1'],'items':[],'status':'PAUSED'}),
            lambda s:s['tasks'][0]['context']['production'].update(requested_action='pause'),
            lambda s:s['errors'].append(dict(s['errors'][0],id='later',code='OTHER')),
        )
        for i,mutate in enumerate(mutations):
            self.state=copy.deepcopy(original);self.task=self.state['tasks'][0];mutate(self.state)
            with self.subTest(i=i):self.assertIsNone(self.plan())

    def test_busy_does_not_allow_parallel_retry(self):
        self.state['runs'].append({'id':'active','task_id':'task-1','status':'running'})
        plan=self.plan();self.assertEqual(plan['status'],'WAITING_QUEUE');self.assertFalse(plan['can_auto_repair'])

    def test_button_dispatch_requeues_same_batch_once_without_new_capture(self):
        self.service.start_lock=asyncio.Lock()
        self.service.repository=SimpleNamespace(state=lambda:self.state,mutate=lambda fn:fn(self.state))
        original_runs=copy.deepcopy(self.state['runs'])
        original_image=copy.deepcopy(self.state['assets'][-1])
        plan=self.plan()
        with patch('app.integrations.production_service.unresolved_business_tickets',return_value=None):
            result=asyncio.run(self.service._apply_repair_plan('task-1',plan))
        self.assertTrue(result['accepted']);self.assertEqual(result['batch_id'],'batch')
        self.assertEqual(self.state['batches'][0]['status'],'QUEUED')
        self.assertEqual(self.task['status'],'QUEUED')
        self.assertEqual(self.state['runs'],original_runs)
        self.assertEqual(self.state['assets'][-1],original_image)
        self.assertEqual(self.task['context']['production']['source_review_adoption_retries'][0]['error_id'],'source-error')
        with patch('app.integrations.production_service.unresolved_business_tickets',return_value=None),self.assertRaises(Exception):
            asyncio.run(self.service._apply_repair_plan('task-1',plan))
