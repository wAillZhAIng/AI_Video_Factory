import asyncio
import copy
import threading
import unittest
from types import MethodType
from unittest.mock import AsyncMock, Mock

from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from app.integrations.production_routes import create_production_router
from app.integrations.production_service import ProductionService
import test_person_version_decision as fixtures


class PersonVersionProductionContinuationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = fixtures.PersonVersionDecisionTests('runTest')
        self.addCleanup(self.fixture.doCleanups)
        await self.fixture.asyncSetUp()
        self.service = self.fixture.production
        self.repository = self.fixture.repository
        self.task_id = self.fixture.task_id
        self.person = self.fixture.old
        self.source = self.fixture.source
        self.service._enqueue_person_auto_in_state = MethodType(ProductionService._enqueue_person_auto_in_state, self.service)
        self.service._schedule_person_serial_resume = Mock()
        self.service.start_from_person_asset = AsyncMock(return_value={'accepted': True, 'batch_id': 'existing-entry-point-only'})
        self.repository.mutate(lambda state: self.fixture.task(state).update(
            collector_result={'decision': 'accepted', 'status': 'READY'}))
        self.repository.mutate(lambda state: self.fixture.task(state)['context'].pop('source_watermark_reviews'))

    async def asyncTearDown(self):
        await self.fixture.asyncTearDown()

    def request(self, **extra):
        return self.fixture.request(continue_production=True, **extra)

    async def approve(self, **extra):
        return await self.fixture.decide(self.person, self.request(**extra))

    async def test_failed_person_approval_registers_exact_head_and_replays_without_dispatching_twice(self):
        before = self.repository.state()
        result = await self.approve()
        after = self.repository.state()
        self.assertEqual(after['runs'], before['runs'])
        self.assertEqual(after['quality_assessments'], before['quality_assessments'])
        task = self.fixture.task(after)
        self.assertEqual((task['status'], task['current_stage']), ('COLLECTED', 'prompt'))
        self.assertEqual(task['context']['ai_cutout_jobs'], self.fixture.task(before)['context']['ai_cutout_jobs'])
        self.assertFalse(task['context'].get('manual_compose', {}).get('auto_resume_required'))
        self.assertNotIn('local_person_adoption', task['context']['production'])
        queue, = task['context']['person_serial_queues']
        member, = queue['items']
        self.assertEqual(result['person_serial_queue_id'], queue['id'])
        self.assertEqual(result['route'], f'/background?task={self.task_id}')
        self.assertEqual((member['task_id'], member['person_asset_id'], member['source_asset_id'], member['manual_review_id']),
            (self.task_id, self.person['id'], self.source['id'], result['review_id']))
        self.assertEqual(self.fixture.review(after)['status'], 'approved')
        self.assertEqual(await self.approve(), result)
        self.assertEqual(self.repository.state(), after)
        self.service._schedule_person_serial_resume.assert_called_once_with(queue['id'])
        self.service.start_from_person_asset.assert_not_awaited()

        await ProductionService.resume_person_serial_queue(self.service, expected_queue_id=queue['id'])
        self.service.start_from_person_asset.assert_awaited_once_with(self.person['id'], expected_serial_queue_id=queue['id'])

    def seed_stopped_local_cutout(self, state):
        task = self.fixture.task(state)
        task.update(status='WAITING_MANUAL', current_stage='quality')
        finished = fixtures.now()
        task['context']['ai_cutout_jobs'] = [{
            'task_id': self.task_id, 'run_id': 'stopped-local-cutout',
            'source_asset_id': self.source['id'], 'source_sha256': self.source['sha256'],
            'provider': 'local', 'status': 'CANCELLED', 'stop_requested': True,
            'error_code': 'AI_STOPPED_BY_USER', 'finished_at': finished,
        }]
        state['runs'].append(dict(id='stopped-local-cutout', task_id=self.task_id, stage='cutout',
            provider='FactoryAICutout', status='failed', progress=30, logs=[], error_code='AI_STOPPED_BY_USER',
            created_at=finished, finished_at=finished))

    async def test_explicit_adoption_after_local_stop_reuses_only_the_selected_person(self):
        self.repository.mutate(self.seed_stopped_local_cutout)
        before = self.repository.state()
        result = await self.approve()
        after = self.repository.state()
        task = self.fixture.task(after)
        self.assertEqual((task['status'], task['current_stage']), ('COLLECTED', 'prompt'))
        self.assertEqual(task['context']['ai_cutout_jobs'], self.fixture.task(before)['context']['ai_cutout_jobs'])
        self.assertEqual(after['runs'], before['runs'])
        self.assertEqual(after['quality_assessments'], before['quality_assessments'])
        self.assertEqual(task['context']['production']['current_person_asset_id'], self.person['id'])
        self.assertEqual(await self.approve(), result)
        await ProductionService.resume_person_serial_queue(self.service, expected_queue_id=result['person_serial_queue_id'])
        self.service.start_from_person_asset.assert_awaited_once_with(
            self.person['id'], expected_serial_queue_id=result['person_serial_queue_id'])

    async def test_stop_receipt_cannot_bypass_another_hold_or_wrong_source(self):
        self.repository.mutate(self.seed_stopped_local_cutout)
        for reason in ('waiting', 'source', 'newer_run'):
            with self.subTest(reason=reason):
                def change(state):
                    context = self.fixture.task(state)['context']
                    if reason == 'waiting':
                        context['production']['waiting'] = {'reason': 'DEPENDENCY_UNAVAILABLE'}
                    else:
                        context['production'].pop('waiting', None)
                        context['ai_cutout_jobs'][-1]['source_sha256'] = '0' * 64 if reason == 'source' else self.source['sha256']
                    if reason == 'newer_run':
                        state['runs'].append(dict(id='newer-unrelated-quality', task_id=self.task_id, stage='quality',
                            provider='Unit', status='failed', progress=100, logs=[], created_at=fixtures.now()))
                self.repository.mutate(change)
                before = self.repository.state()
                with self.assertRaises(HTTPException) as refused:
                    await self.approve()
                self.assertIn('PERSON_VERSION_PRODUCTION_NOT_READY', refused.exception.detail)
                self.assertEqual(self.repository.state(), before)
        self.service._schedule_person_serial_resume.assert_not_called()

    async def test_waiting_review_appends_only_selected_person_without_waking_other_head(self):
        other_id = 'unrelated-queue-owner'
        other_queue = {'id':'unrelated-active-queue', 'status':'ACTIVE', 'cursor':0,
                       'items':[{'task_id':other_id, 'person_asset_id':'other-person'}]}
        def seed(state):
            owner = self.fixture.task(state)
            owner.update(status='WAITING_REVIEW', current_stage='review')
            other = {**copy.deepcopy(owner), 'id':other_id, 'context':{'person_serial_queues':[copy.deepcopy(other_queue)]}}
            state['tasks'].append(other)
        self.repository.mutate(seed)
        result = await self.approve()
        self.assertEqual(result['person_serial_queue_id'], other_queue['id'])
        state = self.repository.state()
        other = next(t for t in state['tasks'] if t['id'] == other_id)
        group, = other['context']['person_serial_queues']
        self.assertEqual(group['items'][0], other_queue['items'][0])
        self.assertEqual(group['cursor'], 0)
        self.assertEqual(group['items'][1]['task_id'], self.task_id)
        self.assertEqual(self.fixture.task(state)['status'], 'COLLECTED')
        self.service._schedule_person_serial_resume.assert_not_called()
        self.service.start_from_person_asset.assert_not_awaited()

    async def test_racing_workers_return_the_committed_review_id(self):
        other_worker = copy.copy(self.service)
        other_worker.start_lock = asyncio.Lock()
        initial_reviews = []
        lock = threading.Lock()
        initial_preflights = threading.Barrier(2, timeout=5)
        verify = self.service._verify_manual_person_media

        def synchronize(task, person, source, record):
            with lock:
                before_commit = len(initial_reviews) < 2
                if before_commit:
                    initial_reviews.append(record['review_id'])
            if before_commit:
                initial_preflights.wait()
            verify(task, person, source, record)

        self.service._verify_manual_person_media = other_worker._verify_manual_person_media = synchronize
        first, second = await asyncio.gather(self.approve(),
            other_worker.person_version_decision(self.person['id'], self.request()))
        self.assertEqual(len(set(initial_reviews)), 2)
        self.assertEqual(first, second)
        self.assertEqual(first['review_id'], self.fixture.review()['id'])
        self.service._schedule_person_serial_resume.assert_called_once_with(first['person_serial_queue_id'])

    async def test_existing_local_approval_can_explicitly_continue_without_second_review(self):
        local = await self.fixture.decide(self.person)
        self.assertNotIn('person_serial_queue_id', local)
        self.assertEqual(self.fixture.task()['context']['production']['local_person_adoption']['mode'], 'LOCAL_MANUAL_ONLY')
        continued = await self.approve(expected_current_person_asset_id=self.person['id'], review_id=local['review_id'])
        self.assertEqual(continued['review_id'], local['review_id'])
        state = self.repository.state()
        task = self.fixture.task(state)
        self.assertFalse(task['context'].get('manual_compose', {}).get('auto_resume_required'))
        self.assertNotEqual(task['context'].get('production_strategy'), 'manual_compose')
        self.assertEqual(sum(a['action']=='review.approve' and a['entity_id']==local['review_id'] for a in state['audits']), 1)

    async def test_existing_exact_first_review_is_not_reopened(self):
        def seed(state):
            task = self.fixture.task(state)
            task.update(status='WAITING_REVIEW', current_stage='review')
            task['context']['production']['first_composition'] = {'person_asset_id':self.person['id'],
                'composition_asset_id':'saved-first-composition', 'human_review':'PENDING'}
        self.repository.mutate(seed)
        before = self.repository.state()
        with self.assertRaises(HTTPException) as stopped:
            await self.approve()
        self.assertIn('PERSON_VERSION_FIRST_REVIEW_EXISTS', stopped.exception.detail)
        self.assertEqual(self.repository.state(), before)
        self.service._schedule_person_serial_resume.assert_not_called()

    async def test_request_cannot_enqueue_if_local_decision_or_queue_admission_fails(self):
        before = self.repository.state()
        app = FastAPI()
        app.include_router(create_production_router(self.service))
        url = f'/api/assets/{self.person["id"]}/person-version-decision'
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://unit') as client:
            for payload in (self.fixture.request(action='reject', continue_production=True),
                            self.fixture.request(continue_production='true')):
                response = await client.post(url, json=payload)
                self.assertEqual(response.status_code, 422, response.text)
        self.service._enqueue_person_auto_in_state = Mock(side_effect=HTTPException(409, 'TEST_ADMISSION_REFUSED'))
        with self.assertRaises(HTTPException):
            await self.approve()
        self.assertEqual(self.repository.state(), before)
        self.service._schedule_person_serial_resume.assert_not_called()
