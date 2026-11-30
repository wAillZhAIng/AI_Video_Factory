import asyncio
from types import MethodType
from unittest.mock import AsyncMock, Mock, patch
from fastapi import HTTPException
from app.integrations.production_service import ProductionService
from test_person_serial_queue import PersonSerialQueueTests

class SerialOneClickAuthorizationTests(PersonSerialQueueTests):
    async def setup_wait(self):
        result = await self.register()
        def seed(s):
            task=next(t for t in s['tasks'] if t['id']==self.first)
            task['context']['person_serial_queues'][0]['last_error']={
                'code':'EXTERNAL_TASK_NOT_AUTHORIZED','message':'许可未包含任务','at':'2026-10-28'}
        self.media.repository.mutate(seed)
        self.production._external_authorization=Mock(return_value={'ready':True})
        self.production._schedule_person_serial_resume=Mock()
        self.production.resume_person_serial_queue=MethodType(ProductionService.resume_person_serial_queue,self.production)
        self.production._serial_guard=Mock()
        self.production.queue_ai_person_handoff=AsyncMock(return_value={'accepted':False})
        return result['queue_id']

    def plan(self, queue_id, task=None):
        return {'action':'RESUME_PERSON_SERIAL_QUEUE','task_id':task or self.first,'queue_id':queue_id,
                'cursor':0,'error_code':'EXTERNAL_TASK_NOT_AUTHORIZED','can_auto_repair':True}

    async def test_restart_waits_until_button_and_click_wakes_bound_queue(self):
        q=await self.setup_wait()
        await self.production.resume_person_serial_queue(expected_queue_id=q)
        self.production.queue_ai_person_handoff.assert_not_awaited()
        with patch('app.integrations.production_service.unresolved_business_tickets',return_value=None):
            result=await self.production._apply_repair_plan(self.first,self.plan(q))
        self.assertTrue(result['accepted']);self.assertEqual(result['paid_requests'],0)
        self.production._schedule_person_serial_resume.assert_called_once_with(q)
        group=next(t for t in self.media.repository.state()['tasks'] if t['id']==self.first)['context']['person_serial_queues'][0]
        self.assertEqual(group['authorization_retry_intent']['queue_id'],q)
        await self.production.resume_person_serial_queue(expected_queue_id=q)
        self.production.queue_ai_person_handoff.assert_awaited_once()
        await self.production.resume_person_serial_queue(expected_queue_id='different')
        self.assertEqual(self.production.queue_ai_person_handoff.await_count,1)

    async def test_stale_identity_authorization_and_unknown_cannot_wake(self):
        q=await self.setup_wait()
        with patch('app.integrations.production_service.unresolved_business_tickets',return_value=None):
            for plan in (self.plan('old-queue'), {**self.plan(q),'cursor':1}, self.plan(q,self.second)):
                with self.assertRaises(HTTPException):
                    await self.production._apply_repair_plan(plan['task_id'],plan)
            self.production._external_authorization.return_value={'ready':False}
            with self.assertRaises(HTTPException): await self.production._apply_repair_plan(self.first,self.plan(q))
            self.production._external_authorization.return_value={'ready':True}
            self.media.repository.mutate(lambda s:s['runs'].append({'id':'unknown-test','task_id':self.first,'stage':'background',
                'provider':'BackgroundRPAAdapter','status':'failed','error_code':'UNKNOWN_EXTERNAL_REQUEST','progress':0,'logs':[],
                'created_at':'2030-01-01T00:00:00Z','resource_info':{}}))
            with self.assertRaises(HTTPException): await self.production._apply_repair_plan(self.first,self.plan(q))
        self.production._schedule_person_serial_resume.assert_not_called()
        group=next(t for t in self.media.repository.state()['tasks'] if t['id']==self.first)['context']['person_serial_queues'][0]
        self.assertNotIn('authorization_retry_intent',group)

    async def test_business_ticket_blocks_intent(self):
        q=await self.setup_wait()
        with patch('app.integrations.production_service.unresolved_business_tickets',return_value={'id':'unknown'}):
            with self.assertRaises(HTTPException): await self.production._apply_repair_plan(self.first,self.plan(q))
        self.production._schedule_person_serial_resume.assert_not_called()

    async def test_plan_only_exposes_ready_action_for_current_queue_item(self):
        q=await self.setup_wait()
        self.production._repair_plan=Mock(side_effect=lambda task: {'action':'OPEN_PERSON_SERIAL_QUEUE','task_id':task,'status':'WAITING_QUEUE'})
        with patch('app.integrations.production_service.probe_status',return_value={'status':'READY','execution_id':'b'*32}), \
             patch('app.integrations.production_service.probe_matches_config',return_value=True), \
             patch('app.integrations.production_service.fixed_chat_url_from_config',return_value='fixed'), \
             patch('app.integrations.production_service.probe_is_genuinely_absent',return_value=False):
            active=self.production.repair_plan(self.first)
            waiting=self.production.repair_plan(self.second)
        self.assertEqual(active['action'],'RESUME_PERSON_SERIAL_QUEUE');self.assertEqual(active['queue_id'],q)
        self.assertEqual(waiting['action'],'OPEN_PERSON_SERIAL_QUEUE')

    async def test_real_repair_entry_persists_one_click_receipt_and_wakes(self):
        q=await self.setup_wait()
        self.production._repair_plan=Mock(return_value={'action':'OPEN_PERSON_SERIAL_QUEUE','task_id':self.first,'status':'WAITING_QUEUE'})
        with patch('app.integrations.production_service.probe_status',return_value={'status':'READY','execution_id':'b'*32}), \
             patch('app.integrations.production_service.probe_matches_config',return_value=True), \
             patch('app.integrations.production_service.fixed_chat_url_from_config',return_value='fixed'), \
             patch('app.integrations.production_service.probe_is_genuinely_absent',return_value=False), \
             patch('app.integrations.production_service.unresolved_business_tickets',return_value=None):
            result=await self.production.repair(self.first)
        self.assertEqual(result['action'],'RESUME_PERSON_SERIAL_QUEUE');self.assertTrue(result['accepted'])
        self.assertEqual(result['repair_receipt']['known_bug_id'],'BG-SERIAL-AUTH-WAIT')
        self.production._schedule_person_serial_resume.assert_called_once_with(q)
        task=next(t for t in self.media.repository.state()['tasks'] if t['id']==self.first)
        self.assertEqual(task['context']['production']['one_click_repair']['action'],'RESUME_PERSON_SERIAL_QUEUE')
        self.assertEqual(task['context']['person_serial_queues'][0]['authorization_retry_intent']['cursor'],0)

    async def test_media_identity_failure_revokes_click_intent(self):
        q=await self.setup_wait()
        with patch('app.integrations.production_service.unresolved_business_tickets',return_value=None):
            await self.production._apply_repair_plan(self.first,self.plan(q))
        self.production._serial_guard.side_effect=HTTPException(409,'PERSON_SERIAL_MEDIA_CHANGED')
        await self.production.resume_person_serial_queue(expected_queue_id=q)
        group=next(t for t in self.media.repository.state()['tasks'] if t['id']==self.first)['context']['person_serial_queues'][0]
        self.assertNotIn('authorization_retry_intent',group)
        self.assertEqual(group['last_error']['code'],'PERSON_SERIAL_MEDIA_CHANGED')
        self.production.queue_ai_person_handoff.assert_not_awaited()

    async def check_unknown_after_click(self, kind):
        q=await self.setup_wait()
        with patch('app.integrations.production_service.unresolved_business_tickets',return_value=None):
            await self.production._apply_repair_plan(self.first,self.plan(q))
        if kind == 'run':
            def unknown(s):
                s['runs'].append({'id':'unknown-after-click','task_id':self.second,'stage':'background',
                    'provider':'BackgroundRPAAdapter','status':'failed','error_code':'UNKNOWN_EXTERNAL_REQUEST',
                    'progress':0,'logs':[],'created_at':'2030-01-01T00:00:00Z','resource_info':{}})
            self.media.repository.mutate(unknown)
        with patch('app.integrations.production_service.unresolved_business_tickets',return_value={'id':'unknown'} if kind=='ticket' else None):
            await self.production.resume_person_serial_queue(expected_queue_id=q)
            await self.production.resume_person_serial_queue()
        self.production.queue_ai_person_handoff.assert_not_awaited()
        group=next(t for t in self.media.repository.state()['tasks'] if t['id']==self.first)['context']['person_serial_queues'][0]
        self.assertNotIn('authorization_retry_intent',group)
        self.assertEqual(group['last_error']['code'],'EXTERNAL_TASK_NOT_AUTHORIZED')
        self.assertEqual(group['last_error']['blocked_reason'],'UNKNOWN_EXTERNAL_REQUEST')

    async def test_unknown_run_after_click_before_wake_and_restart(self):
        await self.check_unknown_after_click('run')

    async def test_unknown_ticket_after_click_before_wake_and_restart(self):
        await self.check_unknown_after_click('ticket')
