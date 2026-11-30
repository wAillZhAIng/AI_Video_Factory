"""Approved person FIFO preflight denial must replace an obsolete review wait."""
import copy
import unittest
from types import MethodType
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException

from app.domain import now
from app.integrations.production_service import ProductionService
import test_person_serial_queue as fixture


class SerialPreflightWaitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = fixture.PersonSerialQueueTests('runTest')
        await self.fixture.asyncSetUp()
        self.production = self.fixture.production
        self.repository = self.fixture.media.repository
        self.task_id = self.fixture.first
        self.queue_id = (await self.fixture.register())['queue_id']
        self.production.resume_person_serial_queue = MethodType(ProductionService.resume_person_serial_queue, self.production)
        self.production._schedule_person_serial_resume = Mock()
        self.production._external_authorization = Mock(return_value={
            'ready': False, 'sha256': 'authorization-before', 'error_code': 'EXTERNAL_TASK_NOT_AUTHORIZED'})
        def ordinary(state):
            task = next(t for t in state['tasks'] if t['id'] == self.task_id)
            person = next(a for a in state['assets'] if a['id'] == self.fixture.person['id'])
            person['status'] = 'approved'
            task['context']['production'].pop('ai_person_handoff', None)
            task['context']['production']['review_approved'] = True
            task['context']['production']['waiting'] = {'reason': 'PERSON_QUALITY_REVIEW_REQUIRED', 'stage': 'review'}
            item = task['context']['person_serial_queues'][0]['items'][0]
            item.update(ai_run_id=None, ordinary_review_id='rev-20300101010101000000-approved')
            state['reviews'].append({'id': item['ordinary_review_id'], 'task_id': self.task_id,
                'asset_id': person['id'], 'status': 'approved', 'issues': [], 'note': 'Actual fixture approval'})
            state['audits'].append({'id': 'approval-audit', 'task_id': self.task_id,
                'action': 'review.approve', 'entity_id': item['ordinary_review_id'], 'message': '', 'created_at': now()})
        self.repository.mutate(ordinary)
        self.production._person_pipeline_entry = Mock(return_value={'stage': 'prompt', 'prompt_id': None})
        self.production._repair_plan = Mock(return_value={'status': 'REVIEW_REQUIRED', 'action': 'OPEN_REVIEW',
            'task_id': self.task_id, 'error_code': 'QUALITY_GEOMETRY_FAIL'})

    async def asyncTearDown(self):
        await self.fixture.asyncTearDown()
        self.fixture.doCleanups()

    def task(self):
        return self.repository.read_task(self.task_id)

    def legacy_refusal(self):
        def seed(state):
            task = next(t for t in state['tasks'] if t['id'] == self.task_id)
            task['context']['person_serial_queues'][0]['last_error'] = {
                'code': 'EXTERNAL_TASK_NOT_AUTHORIZED', 'message': 'preflight rejected', 'at': now()}
        self.repository.mutate(seed)

    async def test_preflight_denial_atomically_replaces_old_review_wait_without_run(self):
        self.production.start_from_person_asset = AsyncMock(side_effect=HTTPException(409, {
            'code': 'EXTERNAL_TASK_NOT_AUTHORIZED', 'message': 'preflight rejected',
            'checks': [{'task_id': self.task_id, 'stage': 'prompt', 'error_code': 'EXTERNAL_TASK_NOT_AUTHORIZED'}]}))
        before = self.repository.state()
        await self.production.resume_person_serial_queue(expected_queue_id=self.queue_id)
        task = self.task()
        self.assertEqual(task['status'], 'WAITING_MANUAL')
        self.assertEqual(task['current_stage'], 'prompt')
        production = task['context']['production']
        self.assertEqual(production['waiting']['reason'], 'EXTERNAL_TASK_NOT_AUTHORIZED')
        self.assertEqual(production['external_authorization_wait']['stage'], 'prompt')
        self.assertEqual(production['external_authorization_wait']['authorization_sha256'], 'authorization-before')
        refusal = task['context']['person_serial_queues'][0]['last_error']
        self.assertEqual((refusal['stage'], refusal['prompt_id']), ('prompt', None))
        self.assertEqual(self.repository.state()['runs'], before['runs'])
        self.assertEqual(self.repository.state()['batches'], before['batches'])

    async def test_legacy_refusal_overrides_stale_quality_plan_read_only_then_one_click(self):
        self.legacy_refusal()
        before = self.repository.state()
        plan = self.production.repair_plan(self.task_id)
        self.assertEqual(plan['status'], 'WAITING_MANUAL')
        self.assertEqual(plan['error_code'], 'EXTERNAL_TASK_NOT_AUTHORIZED')
        self.assertNotEqual(plan['action'], 'OPEN_REVIEW')
        self.assertEqual(self.repository.state(), before)
        self.production._external_authorization.return_value = {'ready': True, 'sha256': 'authorization-after'}
        plan = self.production.repair_plan(self.task_id)
        self.assertEqual(plan['action'], 'RESUME_PERSON_SERIAL_QUEUE')
        with patch('app.integrations.production_service.unresolved_business_tickets', return_value=None):
            result = await self.production._apply_repair_plan(self.task_id, plan)
        self.assertTrue(result['accepted'])
        self.production._schedule_person_serial_resume.assert_called_once_with(self.queue_id)
        task = self.task()
        self.assertEqual(task['status'], 'WAITING_MANUAL')
        self.assertEqual(task['context']['production']['waiting']['reason'], 'EXTERNAL_TASK_NOT_AUTHORIZED')
        self.assertEqual(task['context']['person_serial_queues'][0]['authorization_retry_intent']['queue_id'], self.queue_id)
        # A legacy denial had no authorization fingerprint. Never stamp the new,
        # now-valid license as the refused one, which would immediately re-hold it.
        self.assertIsNone(self.production._external_authorization_hold(task))
        self.production.continue_task = AsyncMock(return_value={'accepted': False})
        with patch('app.integrations.production_service.unresolved_business_tickets', return_value=None):
            await self.production.resume_person_serial_queue(expected_queue_id=self.queue_id)
        self.production.continue_task.assert_awaited_once()
        self.assertEqual(self.production.continue_task.await_args.kwargs['stage'], 'prompt')

    async def test_background_only_preflight_denial_resumes_missing_prompt_entry(self):
        self.production.start_from_person_asset = AsyncMock(side_effect=HTTPException(409, {
            'code': 'EXTERNAL_TASK_NOT_AUTHORIZED', 'message': 'future background denied',
            'checks': [{'task_id': self.task_id, 'stage': 'background', 'error_code': 'EXTERNAL_TASK_NOT_AUTHORIZED'}]}))
        await self.production.resume_person_serial_queue(expected_queue_id=self.queue_id)
        task = self.task()
        self.assertEqual(task['context']['production']['waiting']['stage'], 'background')
        self.assertEqual(task['context']['person_serial_queues'][0]['last_error']['stage'], 'background')
        self.production._external_authorization.return_value = {'ready': True, 'sha256': 'authorization-after'}
        plan = self.production.repair_plan(self.task_id)
        self.assertEqual(plan['action'], 'RESUME_PERSON_SERIAL_QUEUE')
        self.production.continue_task = AsyncMock(return_value={'accepted': False})
        with patch('app.integrations.production_service.unresolved_business_tickets', return_value=None):
            await self.production._apply_repair_plan(self.task_id, plan)
            await self.production.resume_person_serial_queue(expected_queue_id=self.queue_id)
        self.production.continue_task.assert_awaited_once()
        self.assertEqual(self.production.continue_task.await_args.kwargs['stage'], 'prompt')

    async def test_legacy_refusal_does_not_override_pause_unknown_or_changed_approval(self):
        self.legacy_refusal()
        original = copy.deepcopy(self.repository.state())
        for kind in ('paused', 'unknown', 'approval'):
            def alter(state):
                state.clear(); state.update(copy.deepcopy(original))
                task = next(t for t in state['tasks'] if t['id'] == self.task_id)
                if kind == 'paused': task['status'] = 'PAUSED'
                elif kind == 'unknown':
                    state['runs'].append({'id': 'unknown-fixture', 'task_id': self.task_id, 'stage': 'background',
                        'provider': 'BackgroundRPAAdapter', 'status': 'failed', 'progress': 0, 'logs': [],
                        'created_at': now(), 'error_code': 'UNKNOWN_EXTERNAL_REQUEST'})
                else:
                    next(r for r in state['reviews'] if r['id'] == 'rev-20300101010101000000-approved')['status'] = 'rejected'
            self.repository.mutate(alter)
            self.production._external_authorization.return_value = {'ready': True, 'sha256': 'after'}
            self.assertNotEqual(self.production.repair_plan(self.task_id)['action'], 'RESUME_PERSON_SERIAL_QUEUE', kind)

    async def test_poll_does_not_hash_large_media_and_click_rechecks_tamper(self):
        self.legacy_refusal()
        self.production._external_authorization.return_value = {'ready': True, 'sha256': 'after'}
        with patch('app.integrations.production_service.file_hash', side_effect=AssertionError('poll must not hash media')):
            plan = self.production.repair_plan(self.task_id)
        self.assertEqual(plan['action'], 'RESUME_PERSON_SERIAL_QUEUE')
        self.assertIn('preflight_binding', plan)
        source_path = self.fixture.source['storage_path']
        with open(source_path, 'ab') as handle:
            handle.write(b'tampered-after-plan')
        with patch('app.integrations.production_service.unresolved_business_tickets', return_value=None):
            with self.assertRaises(HTTPException):
                await self.production._apply_repair_plan(self.task_id, plan)
        self.production._schedule_person_serial_resume.assert_not_called()
        self.assertNotIn('authorization_retry_intent', self.task()['context']['person_serial_queues'][0])

    async def test_stale_plan_pause_and_person_change_never_report_accepted(self):
        self.legacy_refusal()
        self.production._external_authorization.return_value = {'ready': True, 'sha256': 'after'}
        plan = self.production.repair_plan(self.task_id)
        for changed in ('PAUSED', 'current-person-changed'):
            def alter(state):
                task = next(t for t in state['tasks'] if t['id'] == self.task_id)
                task['status'] = 'PAUSED' if changed == 'PAUSED' else 'COLLECTED'
                if changed != 'PAUSED': task['context']['production']['current_person_asset_id'] = changed
            self.repository.mutate(alter)
            with patch('app.integrations.production_service.unresolved_business_tickets', return_value=None):
                with self.assertRaises(HTTPException):
                    await self.production._apply_repair_plan(self.task_id, plan)
        self.production._schedule_person_serial_resume.assert_not_called()
