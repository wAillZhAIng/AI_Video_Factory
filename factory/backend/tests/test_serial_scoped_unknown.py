import copy
from unittest.mock import patch
from fastapi import HTTPException
from test_serial_one_click_authorization import SerialOneClickAuthorizationTests

class SerialScopedUnknownTests(SerialOneClickAuthorizationTests):
    def seed_unknown(self, *, task_id='unrelated-quarantine', status='QUARANTINED', stage='collector', provider='LegacyCollectorAdapter'):
        def seed(s):
            template=copy.deepcopy(next(t for t in s['tasks'] if t['id']==self.second))
            if task_id not in {self.first,self.second}:
                template.update(id=task_id,status=status)
                s['tasks'].append(template)
            elif task_id==self.second:
                next(t for t in s['tasks'] if t['id']==task_id)['status']=status
            s['runs'].append({'id':'scope-unknown','task_id':task_id,'stage':stage,'provider':provider,
                'status':'failed','error_code':'UNKNOWN_EXTERNAL_REQUEST','progress':0,'logs':[],
                'created_at':'2030-01-01T00:00:00Z','resource_info':{}})
        self.media.repository.mutate(seed)

    async def test_unrelated_quarantined_collector_allows_button_and_wake_without_modifying_evidence(self):
        q=await self.setup_wait();self.seed_unknown()
        before=self.media.repository.state()
        original=next(t for t in before['tasks'] if t['id']=='unrelated-quarantine')
        original_run=next(r for r in before['runs'] if r['id']=='scope-unknown')
        with patch('app.integrations.production_service.unresolved_business_tickets',return_value=None):
            result=await self.production._apply_repair_plan(self.first,self.plan(q))
            self.assertTrue(result['accepted'])
            await self.production.resume_person_serial_queue(expected_queue_id=q)
        self.production.queue_ai_person_handoff.assert_awaited_once()
        after=self.media.repository.state()
        self.assertEqual(next(t for t in after['tasks'] if t['id']=='unrelated-quarantine'),original)
        self.assertEqual(next(r for r in after['runs'] if r['id']=='scope-unknown'),original_run)

    async def test_current_task_collector_unknown_still_blocks(self):
        q=await self.setup_wait();self.seed_unknown(task_id=self.first)
        with patch('app.integrations.production_service.unresolved_business_tickets',return_value=None):
            with self.assertRaises(HTTPException): await self.production._apply_repair_plan(self.first,self.plan(q))
        self.production._schedule_person_serial_resume.assert_not_called()

    async def test_other_nonquarantined_collector_unknown_still_blocks(self):
        q=await self.setup_wait();self.seed_unknown(status='FAILED')
        with patch('app.integrations.production_service.unresolved_business_tickets',return_value=None):
            with self.assertRaises(HTTPException): await self.production._apply_repair_plan(self.first,self.plan(q))
        self.production._schedule_person_serial_resume.assert_not_called()

    async def test_other_quarantined_prompt_unknown_still_blocks(self):
        q=await self.setup_wait();self.seed_unknown(stage='prompt',provider='LegacyPromptAdapter')
        with patch('app.integrations.production_service.unresolved_business_tickets',return_value=None):
            with self.assertRaises(HTTPException): await self.production._apply_repair_plan(self.first,self.plan(q))
        self.production._schedule_person_serial_resume.assert_not_called()

    async def test_other_quarantined_wrong_collector_provider_still_blocks(self):
        q=await self.setup_wait();self.seed_unknown(provider='OtherCollectorAdapter')
        with patch('app.integrations.production_service.unresolved_business_tickets',return_value=None):
            with self.assertRaises(HTTPException): await self.production._apply_repair_plan(self.first,self.plan(q))
        self.production._schedule_person_serial_resume.assert_not_called()

    async def test_quarantined_unknown_collector_appears_after_click_is_not_a_conflict(self):
        q=await self.setup_wait()
        with patch('app.integrations.production_service.unresolved_business_tickets',return_value=None):
            await self.production._apply_repair_plan(self.first,self.plan(q))
            self.seed_unknown()
            await self.production.resume_person_serial_queue(expected_queue_id=q)
        self.production.queue_ai_person_handoff.assert_awaited_once()

    async def test_unrelated_background_unknown_appears_after_click_still_blocks(self):
        q=await self.setup_wait()
        with patch('app.integrations.production_service.unresolved_business_tickets',return_value=None):
            await self.production._apply_repair_plan(self.first,self.plan(q))
            self.seed_unknown(stage='background',provider='BackgroundRPAAdapter')
            await self.production.resume_person_serial_queue(expected_queue_id=q)
        self.production.queue_ai_person_handoff.assert_not_awaited()
        group=next(t for t in self.media.repository.state()['tasks'] if t['id']==self.first)['context']['person_serial_queues'][0]
        self.assertNotIn('authorization_retry_intent',group)
        self.assertEqual(group['last_error']['blocked_reason'],'UNKNOWN_EXTERNAL_REQUEST')

    async def test_unknown_arriving_after_click_is_checked_again_inside_start_lock(self):
        q=await self.setup_wait()
        with patch('app.integrations.production_service.unresolved_business_tickets',return_value=None):
            await self.production._apply_repair_plan(self.first,self.plan(q))
            self.seed_unknown(stage='prompt',provider='LegacyPromptAdapter')
            with self.assertRaises(HTTPException) as exc:
                await self.production.start([self.first],serial_queue_id=q)
        self.assertIn('UNKNOWN_EXTERNAL_REQUEST',str(exc.exception.detail))
        self.assertFalse(any(b.get('status') in {'QUEUED','RUNNING'} for b in self.media.repository.state()['batches']))

    async def test_ticket_arriving_after_click_is_checked_again_inside_start_lock(self):
        q=await self.setup_wait()
        with patch('app.integrations.production_service.unresolved_business_tickets',return_value=None):
            await self.production._apply_repair_plan(self.first,self.plan(q))
        with patch('app.integrations.production_service.unresolved_business_tickets',return_value={'id':'late-unknown'}):
            with self.assertRaises(HTTPException) as exc:
                await self.production.start([self.first],serial_queue_id=q)
        self.assertIn('UNKNOWN_EXTERNAL_REQUEST',str(exc.exception.detail))
        self.assertFalse(any(b.get('status') in {'QUEUED','RUNNING'} for b in self.media.repository.state()['batches']))

    async def test_status_only_unknown_on_current_task_blocks(self):
        from app.integrations.production_service import _serial_unknown_run_blocks
        state={'tasks':[{'id':'current','status':'COLLECTED'}], 'runs':[{'task_id':'current',
            'stage':'collector','provider':'LegacyCollectorAdapter','status':'unknown_external_result','error_code':None}]}
        self.assertTrue(_serial_unknown_run_blocks(state,'current'))

    async def test_status_only_unknown_background_other_task_blocks(self):
        from app.integrations.production_service import _serial_unknown_run_blocks
        state={'tasks':[{'id':'other','status':'QUARANTINED'}], 'runs':[{'task_id':'other',
            'stage':'background','provider':'BackgroundRPAAdapter','status':'unknown_external_request','error_code':None}]}
        self.assertTrue(_serial_unknown_run_blocks(state,'current'))

    async def test_status_only_other_quarantined_collector_remains_isolated(self):
        from app.integrations.production_service import _serial_unknown_run_blocks
        state={'tasks':[{'id':'other','status':'QUARANTINED'}], 'runs':[{'task_id':'other',
            'stage':'collector','provider':'LegacyCollectorAdapter','status':'unknown_external_result','error_code':None}]}
        self.assertFalse(_serial_unknown_run_blocks(state,'current'))
