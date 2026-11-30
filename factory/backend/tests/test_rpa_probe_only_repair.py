import json
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch, AsyncMock
from test_real_review import ReviewFixture
from app.integrations.shadowbot_runtime_repair import unresolved_business_tickets, ensure_factory_consumer
from app.integrations import rpa_probe

class ProbeOnlyRepairTests(ReviewFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.prepare('person')
        def failed(state):
            state['tasks'][0].update(status='FAILED', current_stage='quality')
            state['runs']=[{'id':'run-local','task_id':'unit-task','stage':'cutout','provider':'FactoryAICutout',
                'status':'failed','error_code':'AI_FOREGROUND_SEMANTIC_MASK_DEGENERATE'}]
        self.repository.mutate(failed)
        self.production.continue_task=AsyncMock(side_effect=AssertionError('must not resume'))
        self.production._wait=Mock(side_effect=AssertionError('must not change task status'))
        self.production.ai_repair_handler=AsyncMock(side_effect=AssertionError('must not restart AI'))
        (self.production.settings.legacy_video_auto_root/'config.yaml').write_text('rpa_chatgpt_url: https://chatgpt.com/c/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee\n')
        self.phase='stale'
        self.probe=lambda _: {'status':'WAITING_MANUAL','error_code':'RPA_PROBE_STALE','execution_id':'b'*32} if self.phase=='stale' else {'status':'READY','execution_id':'b'*32}
        self.patcher=patch('app.integrations.production_service.probe_status',side_effect=lambda p:self.probe(p))
        self.patcher.start();self.addCleanup(self.patcher.stop)
        matches=patch('app.integrations.production_service.probe_matches_config',return_value=True)
        matches.start();self.addCleanup(matches.stop)
        absent=patch('app.integrations.production_service.probe_is_genuinely_absent',return_value=False)
        absent.start();self.addCleanup(absent.stop)
        self.calls=[]
        def handler(*args,**kwargs):
            self.calls.append((args,kwargs));self.phase='ready'
            return {'ready':False,'started':True,'paid_requests':0}
        self.production.rpa_runtime_repair=handler

    def create_ticket(self, *, task='unit-task', action='generate', completed=False, identity='a'*64):
        root=self.production.settings.storage_root/'rpa'
        queue=root/'rpa_queue';queue.mkdir(parents=True,exist_ok=True)
        directory=root/'jobs'/task/'BG01';directory.mkdir(parents=True,exist_ok=True)
        identifier='b'*32
        request={'identity':identity,'execution_id':identifier,'action':action}
        path=directory/'background_image_request.json';path.write_text(json.dumps(request))
        (queue/(identifier+'.json')).write_text(json.dumps({'identity':identity,'execution_id':identifier,'request_path':str(path)}))
        if completed:
            (directory/'rpa_response.json').write_text(json.dumps({'identity':identity,'execution_id':identifier,'status':'completed'}))
        return path

    async def test_one_click_restores_probe_without_advancing_failed_person(self):
        before=self.repository.state();plan=self.production.repair_plan('unit-task')
        self.assertEqual(plan['action'],'RESTORE_RPA_PROBE_ONLY');self.assertEqual(plan['known_bug_id'],'BG-RPA-CONSUMER')
        result=await self.production.repair('unit-task')
        self.assertEqual(result['status'],'READY');self.assertEqual(result['paid_requests'],0)
        after=self.repository.state();self.assertEqual(after['tasks'][0]['status'],before['tasks'][0]['status'])
        self.assertEqual(after['tasks'][0]['current_stage'],before['tasks'][0]['current_stage'])
        self.assertEqual(after['assets'],before['assets']);self.assertEqual(after['runs'],before['runs'])
        self.assertEqual(after['batches'],before['batches']);self.assertEqual(after['reviews'],before['reviews'])
        self.assertEqual(len(self.calls),1);self.assertTrue(self.calls[0][1]['probe_only'])
        self.production.continue_task.assert_not_awaited();self.production.ai_repair_handler.assert_not_awaited();self.production._wait.assert_not_called()
        self.assertNotEqual(self.production.repair_plan('unit-task')['action'],'RESTORE_RPA_PROBE_ONLY')

    async def test_system_page_failure_matches_bounded_probe_only_repair(self):
        self.probe=lambda _: {'status':'MISSING','error_code':'RPA_PROBE_SYSTEM_PAGE','execution_id':'b'*32} if self.phase=='stale' else {'status':'READY','execution_id':'c'*32}
        self.assertEqual(self.production.repair_plan('unit-task')['action'], 'RESTORE_RPA_PROBE_ONLY')
        result=await self.production.repair('unit-task')
        self.assertEqual(result['status'], 'READY')
        self.assertEqual(result['paid_requests'], 0)
        self.assertTrue(self.calls[0][1]['probe_only'])
        self.production.continue_task.assert_not_awaited()

    async def test_exhausted_system_page_requires_explicit_current_probe_id(self):
        from fastapi import HTTPException
        self.probe=lambda _: {'status':'MISSING','error_code':'RPA_PROBE_SYSTEM_PAGE_RETRY_EXHAUSTED','execution_id':'b'*32,'message':'请在 Chrome 打开已配置的固定对话'} if self.phase=='stale' else {'status':'READY','execution_id':'c'*32}
        plan=self.production.repair_plan('unit-task')
        self.assertEqual(plan['action'], 'RESTORE_RPA_PROBE_ONLY')
        self.assertEqual(plan['probe_recheck_of'],'b'*32)
        self.assertIn('请在 Chrome 打开',plan['message'])
        with self.assertRaises(HTTPException): await self.production.repair('unit-task')
        with self.assertRaises(HTTPException): await self.production.repair('unit-task',expected_probe_recheck='a'*32)
        self.assertFalse(self.calls)
        result=await self.production.repair('unit-task',expected_probe_recheck='b'*32)
        self.assertEqual(result['status'],'READY')
        self.assertEqual(result['paid_requests'],0)
        with self.assertRaises(HTTPException): await self.production.repair('unit-task',expected_probe_recheck='b'*32)
        self.assertEqual(len(self.calls),1)

    async def test_loading_snapshot_needs_explicit_current_probe_click(self):
        from fastapi import HTTPException
        self.probe=lambda _: {'status':'WAITING_MANUAL','error_code':'CHATGPT_PAGE_LOADING','execution_id':'b'*32,'message':'临时输入框'} if self.phase=='stale' else {'status':'READY','execution_id':'c'*32}
        plan=self.production.repair_plan('unit-task')
        self.assertEqual(plan['action'],'RESTORE_RPA_PROBE_ONLY');self.assertEqual(plan['probe_recheck_of'],'b'*32)
        with self.assertRaises(HTTPException): await self.production.repair('unit-task')
        with self.assertRaises(HTTPException): await self.production.repair('unit-task',expected_probe_recheck='a'*32)
        self.assertFalse(self.calls)
        result=await self.production.repair('unit-task',expected_probe_recheck='b'*32)
        self.assertEqual(result['status'],'READY');self.assertEqual(result['paid_requests'],0)
        with self.assertRaises(HTTPException): await self.production.repair('unit-task',expected_probe_recheck='b'*32)
        self.assertEqual(len(self.calls),1)

    async def test_loading_snapshot_does_not_override_unknown_business(self):
        self.probe=lambda _: {'status':'WAITING_MANUAL','error_code':'CHATGPT_PAGE_LOADING','execution_id':'b'*32,'message':'临时输入框'}
        self.create_ticket()
        self.assertNotEqual(self.production.repair_plan('unit-task')['action'],'RESTORE_RPA_PROBE_ONLY')
        self.assertFalse(self.calls)

    async def test_old_probe_missing_security_evidence_requires_bound_recheck(self):
        from fastapi import HTTPException
        self.probe=lambda _: {'status':'WAITING_MANUAL','error_code':'CHATGPT_PROBE_RECHECK_REQUIRED','execution_id':'b'*32,'message':'需重新检查'} if self.phase=='stale' else {'status':'READY','execution_id':'c'*32}
        plan=self.production.repair_plan('unit-task')
        self.assertEqual(plan['action'],'RESTORE_RPA_PROBE_ONLY');self.assertEqual(plan['probe_recheck_of'],'b'*32)
        with self.assertRaises(HTTPException): await self.production.repair('unit-task')
        result=await self.production.repair('unit-task',expected_probe_recheck='b'*32)
        self.assertEqual(result['status'],'READY');self.assertEqual(result['paid_requests'],0)

    async def test_terminal_probe_blocker_returns_immediately(self):
        import asyncio
        for code in ('CHATGPT_VERIFICATION_REQUIRED','chatgpt_verification_required','chatgpt_image_limit_reached','CHATGPT_LOGIN_REQUIRED','CHATGPT_EXISTING_DRAFT',
                     'CHATGPT_COMPOSER_UNVERIFIED','CHATGPT_COMPOSER_AMBIGUOUS'):
            self.phase='stale';self.calls.clear()
            self.probe=lambda _, code=code: {'status':'WAITING_MANUAL','error_code':'CHATGPT_PAGE_LOADING','execution_id':'b'*32,'message':'加载中'} if self.phase=='stale' else {'status':'WAITING_MANUAL','error_code':code,'execution_id':'c'*32,'message':'终止检查'}
            result=await asyncio.wait_for(self.production.repair('unit-task',expected_probe_recheck='b'*32),1)
            self.assertEqual(result['status'],'WAITING_MANUAL');self.assertEqual(result['error_code'],code)
            self.assertEqual(result['paid_requests'],0)

    async def test_loading_one_click_runs_real_consumer_guard_and_new_unpaid_probe(self):
        import time
        from app.integrations.shadowbot_runtime_repair import APP_ID, APP_NAME
        from app.integrations import production_service as production_module
        self.patcher.stop()
        storage=self.production.settings.storage_root
        legacy=self.production.settings.legacy_video_auto_root
        consumer=legacy/'shadowbot_chatgpt.py';consumer.write_text('isolated unpaid consumer')
        url='https://chatgpt.com/c/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
        # The controller derives Factory's root from its module path. Redirect
        # that path for this integration fixture as well as the fake home;
        # never overwrite the live checkout's consumer entry during a test.
        factory=storage/'isolated-factory'
        expected=factory/'scripts/shadowbot_factory_task.py'
        self.assertTrue(expected.resolve().is_relative_to(storage.resolve()))  # Guard BEFORE any fixture write.
        expected.parent.mkdir(parents=True,exist_ok=True)
        expected.write_text('unit-only fixture')
        controller_path=factory/'backend/app/integrations/production_service.py'
        home=storage/'fake-home'
        installed=home/'Library/Application Support/Shadowbot/users/955756821028474882/apps'/APP_ID/'xbot_robot/factory_task.py'
        installed.parent.mkdir(parents=True,exist_ok=True);installed.write_bytes(expected.read_bytes())
        client=Mock();client.request.return_value={'loggedIn':True,'task':{'running':{'appId':APP_ID,'appName':APP_NAME,'taskId':'running-fixture'},'queueLength':0}}
        with patch.object(rpa_probe,'CONSUMER_SHA256',hashlib.sha256(consumer.read_bytes()).hexdigest()), \
             patch('app.integrations.shadowbot_runtime_repair.Path.home',return_value=home), \
             patch.object(production_module,'__file__',str(controller_path)):
            old=rpa_probe.create_probe(storage,url,consumer);state=json.loads((storage/'rpa/probe.json').read_text())
            ticket=storage/'rpa/rpa_queue'/(old['execution_id']+'.json');claim=json.loads(ticket.read_text());claim['claimed_at']=time.time()
            ticket.with_name(old['execution_id']+'.claim.json').write_text(json.dumps(claim))
            response=Path(old['request_path']).parent/'rpa_response.json'
            response.write_text(json.dumps({'status':'completed','identity':state['identity'],'execution_id':old['execution_id'],
              'snapshot':{'page_alerts':[],'url':url,'editors':[{'id':'pending-conversation-input'}],'buttons':[]}}))
            before=response.read_bytes()
            self.assertEqual(self.production.repair_plan('unit-task')['probe_recheck_of'],old['execution_id'])
            def runtime(*args,**kwargs):
                def claim_and_complete(**options):
                    fresh=kwargs['prepare_probe'](**options);st=json.loads((storage/'rpa/probe.json').read_text())
                    p=storage/'rpa/rpa_queue'/(fresh['execution_id']+'.json');c=json.loads(p.read_text());c['claimed_at']=time.time()
                    p.with_name(fresh['execution_id']+'.claim.json').write_text(json.dumps(c))
                    (Path(fresh['request_path']).parent/'rpa_response.json').write_text(json.dumps({'status':'completed','identity':st['identity'],
                      'execution_id':fresh['execution_id'],'snapshot':{'page_alerts':[],'url':url,'editors':[{'tag':'DIV','id':'','role':'textbox','editable':'true','label':'询问 ChatGPT','input_text':'','disabled':False}],'buttons':[]}}))
                    return fresh
                return ensure_factory_consumer(*args,client=client,probe_only=True,prepare_probe=claim_and_complete)
            self.production.rpa_runtime_repair=runtime
            result=await self.production.repair('unit-task',expected_probe_recheck=old['execution_id'])
            self.assertEqual(result['status'],'READY');self.assertEqual(result['paid_requests'],0)
            self.assertEqual(response.read_bytes(),before)
            client.request.assert_called_once_with('GET','/api/v1/system/state')
            self.assertTrue(expected.resolve().is_relative_to(storage.resolve()))
            self.assertTrue(installed.resolve().is_relative_to(storage.resolve()))
            self.production.continue_task.assert_not_awaited()

    async def test_explicit_recheck_never_bypasses_unknown_business(self):
        from fastapi import HTTPException
        self.probe=lambda _: {'status':'MISSING','error_code':'RPA_PROBE_SYSTEM_PAGE_RETRY_EXHAUSTED','execution_id':'b'*32,'message':'请在 Chrome 打开固定对话'}
        self.create_ticket()
        self.assertFalse(self.production.repair_plan('unit-task')['can_auto_repair'])
        with self.assertRaises(HTTPException):
            await self.production.repair('unit-task',expected_probe_recheck='b'*32)
        self.assertFalse(self.calls)

    async def test_two_failed_probes_then_manual_one_click_rechecks_without_business(self):
        import time
        from fastapi import HTTPException
        self.patcher.stop()  # Exercise real probe evidence and planning.
        storage=self.production.settings.storage_root
        consumer=self.production.settings.legacy_video_auto_root/'shadowbot_chatgpt.py'
        consumer.write_text('isolated unpaid consumer')
        url='https://chatgpt.com/c/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
        with patch.object(rpa_probe,'CONSUMER_SHA256',hashlib.sha256(consumer.read_bytes()).hexdigest()):
            first=rpa_probe.create_probe(storage,url,consumer)
            def fail(probe):
                state=json.loads((storage/'rpa/probe.json').read_text())
                ticket=storage/'rpa/rpa_queue'/(probe['execution_id']+'.json')
                claim=json.loads(ticket.read_text());claim['claimed_at']=time.time()
                ticket.with_name(probe['execution_id']+'.claim.json').write_text(json.dumps(claim))
                receipt=Path(probe['request_path']).parent/'rpa_response.json'
                receipt.write_text(json.dumps({'status':'failed','identity':state['identity'],
                  'execution_id':probe['execution_id'],'error':rpa_probe.SYSTEM_PAGE_DEBUGGER_ERROR+' stack'}))
                return receipt
            old_receipt=fail(first)
            second=rpa_probe.prepare_probe_for_consumer(storage,self.production.settings.legacy_video_auto_root/'config.yaml',consumer)
            second_receipt=fail(second)
            old_bytes=old_receipt.read_bytes();second_bytes=second_receipt.read_bytes()
            self.assertEqual(rpa_probe.probe_status(storage)['error_code'],'RPA_PROBE_SYSTEM_PAGE_RETRY_EXHAUSTED')
            # Simulate the desktop fixed page being opened, and the consumer
            # returning the actual URL/editor snapshot for the new probe.
            def consumer_after_user_opens_page(*args,**kwargs):
                third=kwargs['prepare_probe']()
                state=json.loads((storage/'rpa/probe.json').read_text())
                ticket=storage/'rpa/rpa_queue'/(third['execution_id']+'.json')
                claim=json.loads(ticket.read_text());claim['claimed_at']=time.time()
                ticket.with_name(third['execution_id']+'.claim.json').write_text(json.dumps(claim))
                (Path(third['request_path']).parent/'rpa_response.json').write_text(json.dumps({
                  'status':'completed','identity':state['identity'],'execution_id':third['execution_id'],
                  'snapshot':{'page_alerts':[],'url':url,'editors':[{'tag':'DIV','id':'','role':'textbox','editable':'true','label':'询问 ChatGPT','input_text':'','disabled':False}],'buttons':[]}}))
                return {'started':True,'paid_requests':0}
            self.production.rpa_runtime_repair=consumer_after_user_opens_page
            plan=self.production.repair_plan('unit-task')
            self.assertEqual(plan['probe_recheck_of'],second['execution_id'])
            result=await self.production.repair('unit-task',expected_probe_recheck=second['execution_id'])
            self.assertEqual(result['status'],'READY');self.assertEqual(result['paid_requests'],0)
            self.assertEqual(old_receipt.read_bytes(),old_bytes);self.assertEqual(second_receipt.read_bytes(),second_bytes)
            with self.assertRaises(HTTPException):
                await self.production.repair('unit-task',expected_probe_recheck=second['execution_id'])
            self.assertIsNone(unresolved_business_tickets(storage))
            self.production.continue_task.assert_not_awaited()

    async def test_pending_same_task_and_other_task_block_consumer(self):
        for task in ('unit-task','different-task'):
            with self.subTest(task=task):
                path=self.create_ticket(task=task)
                self.assertEqual(unresolved_business_tickets(self.production.settings.storage_root),'RPA_BUSINESS_REQUEST_UNCONFIRMED')
                self.assertFalse(self.production.repair_plan('unit-task')['can_auto_repair'])
                client=Mock();result=ensure_factory_consumer(self.production.settings.storage_root,'/tmp','unit-task',client=client,probe_only=True)
                self.assertEqual(result['error_code'],'RPA_BUSINESS_REQUEST_UNCONFIRMED');client.request.assert_not_called()
                (self.production.settings.storage_root/'rpa/rpa_queue'/('b'*32+'.json')).unlink();path.unlink()

    async def test_completed_business_must_match_receipt(self):
        path=self.create_ticket(completed=True)
        self.assertIsNone(unresolved_business_tickets(self.production.settings.storage_root))
        response=path.parent/'rpa_response.json';response.write_text(json.dumps({'status':'completed','identity':'wrong','execution_id':'b'*32}))
        self.assertEqual(unresolved_business_tickets(self.production.settings.storage_root),'RPA_BUSINESS_REQUEST_UNCONFIRMED')

    async def test_historical_recovery_claims_accept_only_matching_completed_business(self):
        path=self.create_ticket(completed=True);root=self.production.settings.storage_root/'rpa/rpa_queue'
        ticket={'identity':'a'*64,'execution_id':'b'*32,'request_path':str(path)}
        fingerprint='123456abcdef'
        cases=[('.claim.json',{}),('.download-recovery.claim.json',{'action':'resume_download_only','paid_requests':0}),
               ('.download-recovery-'+fingerprint+'.claim.json',{'action':'resume_download_only','paid_requests':0,'handler_fingerprint':fingerprint}),
               ('.send-recovery-'+fingerprint+'.claim.json',{'action':'resume_send_only','paid_requests':0,'handler_fingerprint':fingerprint}),
               ('.presubmit-recovery-'+fingerprint+'.claim.json',{'action':'resume_before_submit','paid_requests':0,'handler_fingerprint':fingerprint})]
        for suffix,extra in cases:(root/('b'*32+suffix)).write_text(json.dumps({**ticket,**extra}))
        self.assertIsNone(unresolved_business_tickets(self.production.settings.storage_root))
        bad=root/('b'*32+'.send-recovery-'+fingerprint+'.claim.json');bad.write_text(json.dumps({**ticket,'action':'resume_send_only','paid_requests':0,'handler_fingerprint':'bad'}))
        self.assertEqual(unresolved_business_tickets(self.production.settings.storage_root),'RPA_QUEUE_IDENTITY_INVALID')
        bad.write_text(json.dumps({**ticket,'action':'resume_send_only','paid_requests':0,'handler_fingerprint':fingerprint}))
        (path.parent/'rpa_response.json').unlink()
        self.assertEqual(unresolved_business_tickets(self.production.settings.storage_root),'RPA_BUSINESS_REQUEST_UNCONFIRMED')

    async def test_unknown_background_run_and_running_batch_block(self):
        self.repository.mutate(lambda s:s['runs'].append({'id':'other','task_id':'other-task','stage':'background','status':'failed','error_code':'UNKNOWN_EXTERNAL_REQUEST'}))
        self.assertFalse(self.production.repair_plan('unit-task')['can_auto_repair'])
        self.repository.mutate(lambda s:(s['runs'].pop(),s['batches'].append({'id':'batch','status':'RUNNING'})))
        self.assertFalse(self.production.repair_plan('unit-task')['can_auto_repair'])

    async def test_orphan_claim_and_invalid_ticket_fail_closed(self):
        queue=self.production.settings.storage_root/'rpa/rpa_queue';queue.mkdir(parents=True)
        orphan=queue/('c'*32+'.claim.json');orphan.write_text('{}')
        self.assertEqual(unresolved_business_tickets(self.production.settings.storage_root),'RPA_QUEUE_IDENTITY_INVALID')
        orphan.unlink();(queue/'bad.json').write_text('{}')
        self.assertEqual(unresolved_business_tickets(self.production.settings.storage_root),'RPA_QUEUE_IDENTITY_INVALID')

    async def test_real_unpaid_probe_is_permitted_but_spoofed_probe_is_not(self):
        root=self.production.settings.storage_root
        consumer=root/'consumer.py';consumer.write_text('isolated probe consumer')
        with patch.object(rpa_probe,'CONSUMER_SHA256',hashlib.sha256(consumer.read_bytes()).hexdigest()):
            result=rpa_probe.create_probe(root,'https://chatgpt.com/c/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee',consumer)
        self.assertEqual(result['paid_requests'],0)
        self.assertIsNone(unresolved_business_tickets(root))
        request=Path(result['request_path']);value=json.loads(request.read_text());value['identity']='a'*64
        request.write_text(json.dumps(value));queue=root/'rpa/rpa_queue'/(value['execution_id']+'.json')
        ticket=json.loads(queue.read_text());ticket['identity']='a'*64;queue.write_text(json.dumps(ticket))
        self.assertEqual(unresolved_business_tickets(root),'RPA_QUEUE_IDENTITY_INVALID')

    async def test_no_response_does_not_change_failed_task(self):
        self.production.rpa_runtime_repair=lambda *a,**k:{'started':False,'error_code':'RPA_LOGIN_REQUIRED','message':'需登录'}
        result=await self.production.repair('unit-task')
        self.assertEqual(result['status'],'WAITING_MANUAL');self.assertEqual(result['error_code'],'RPA_LOGIN_REQUIRED')
        self.assertEqual(self.repository.state()['tasks'][0]['status'],'FAILED')

    async def test_ready_for_old_chat_never_claims_current_chat_ready(self):
        def existing_consumer(*args,**kwargs):
            self.phase='ready'
            return {'started':False}
        self.production.rpa_runtime_repair=existing_consumer
        with patch('app.integrations.production_service.probe_matches_config',return_value=False):
            result=await self.production.repair('unit-task')
        self.assertEqual(result['status'],'WAITING_MANUAL')
        self.assertEqual(result['error_code'],'RPA_FIXED_CHAT_CHANGED')
        self.assertEqual(self.repository.state()['tasks'][0]['status'],'FAILED')

class ProbeRenewalTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.consumer=self.root/'consumer.py';self.consumer.write_text('probe-only')
        patcher=patch.object(rpa_probe,'CONSUMER_SHA256',hashlib.sha256(self.consumer.read_bytes()).hexdigest())
        patcher.start();self.addCleanup(patcher.stop)
        self.url='https://chatgpt.com/c/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
        self.other='https://chatgpt.com/c/ffffffff-bbbb-cccc-dddd-eeeeeeeeeeee'
        self.config=self.root/'config.yaml';self.config.write_text('rpa_chatgpt_url: '+self.url+'\n')
        self.old=rpa_probe.create_probe(self.root,self.url,self.consumer)
        self.old_id=self.old['execution_id'];self.probe=self.root/'rpa/probe.json'
        old=json.loads(self.probe.read_text());old['created_at']-=300;self.probe.write_text(json.dumps(old))
        self.request=Path(old['request_path']);self.ticket=self.root/'rpa/rpa_queue'/(self.old_id+'.json')
        self.claim=self.root/'rpa/rpa_queue'/(self.old_id+'.claim.json')

    def create_claim(self):
        ticket=json.loads(self.ticket.read_text());ticket['claimed_at']=int(__import__('time').time())-250
        self.claim.write_text(json.dumps(ticket))

    def actual_legacy_next_request(self):
        import importlib.util
        path=Path('/Users/xiaoyao/video_auto/shadowbot_chatgpt.py')
        if not path.is_file(): self.skipTest('installed legacy consumer unavailable')
        spec=importlib.util.spec_from_file_location('probe_test_legacy_consumer',path)
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        return module.next_request(str(self.root/'rpa/rpa_queue'))

    def test_stale_unclaimed_same_chat_reuses_exact_ticket(self):
        old=self.ticket.read_bytes()
        current=rpa_probe.prepare_probe_for_consumer(self.root,self.config,self.consumer)
        self.assertEqual(current['execution_id'],self.old_id);self.assertEqual(self.ticket.read_bytes(),old)
        self.assertFalse(self.claim.exists())

    def test_no_current_window_reopens_only_fixed_chrome_and_retries_one_unpaid_probe(self):
        def record_failure(request_path):
            request = json.loads(request_path.read_text())
            response = request_path.parent/'rpa_response.json'
            response.write_text(json.dumps({
                'identity':request['identity'], 'execution_id':request['execution_id'],
                'status':'failed', 'error':rpa_probe.CHROME_WINDOW_MISSING_ERROR+' stack'}))
            return response

        self.create_claim()
        original = record_failure(self.request)
        original_bytes = original.read_bytes()
        with patch.object(rpa_probe.subprocess, 'run') as launch:
            current = rpa_probe.prepare_probe_for_consumer(self.root,self.config,self.consumer)
            self.assertNotEqual(current['execution_id'], self.old_id)
            self.assertEqual(current['paid_requests'], 0)
            launch.assert_called_once_with(['/usr/bin/open','-b','com.google.Chrome',self.url],check=True,timeout=15)
            request = Path(current['request_path'])
            queue_ticket = self.root/'rpa/rpa_queue'/(current['execution_id']+'.json')
            claim = json.loads(queue_ticket.read_text())
            claim['claimed_at'] = __import__('time').time()
            queue_ticket.with_suffix('.claim.json').write_text(json.dumps(claim))
            record_failure(request)
            with self.assertRaisesRegex(ValueError,'RPA_PROBE_RESULT_NOT_RETRYABLE'):
                rpa_probe.prepare_probe_for_consumer(self.root,self.config,self.consumer)
            self.assertEqual(launch.call_count, 1)
        self.assertEqual(original.read_bytes(), original_bytes)

    def test_extension_connection_retries_once_without_a_background_request(self):
        import os, time
        self.create_claim()
        state = json.loads(self.probe.read_text())
        response = self.request.parent/'rpa_response.json'
        response.write_text(json.dumps({
            'identity': state['identity'], 'execution_id': self.old_id, 'status': 'failed',
            'error': 'Message:' + rpa_probe.EXTENSION_CONNECTION_ERROR + ',NativeMessage:timeout',
        }))
        os.utime(response, (time.time()-300, time.time()-300))
        before = response.read_bytes()
        self.assertEqual(rpa_probe.probe_status(self.root)['error_code'], 'RPA_PROBE_EXTENSION_CONNECTION')

        renewed = rpa_probe.prepare_probe_for_consumer(self.root, self.config, self.consumer)
        self.assertNotEqual(renewed['execution_id'], self.old_id)
        self.assertEqual(renewed['paid_requests'], 0)
        self.assertEqual(response.read_bytes(), before)
        renewed_state = json.loads(self.probe.read_text())
        self.assertEqual(renewed_state['extension_retry_of'], self.old_id)

        ticket = json.loads((self.root/'rpa/rpa_queue'/(renewed['execution_id']+'.json')).read_text())
        ticket['claimed_at'] = time.time()
        (self.root/'rpa/rpa_queue'/(renewed['execution_id']+'.claim.json')).write_text(json.dumps(ticket))
        renewed_response = Path(renewed['request_path']).parent/'rpa_response.json'
        renewed_response.write_text(json.dumps({
            'identity': renewed_state['identity'], 'execution_id': renewed['execution_id'], 'status': 'failed',
            'error': 'Message:' + rpa_probe.EXTENSION_CONNECTION_ERROR + ',NativeMessage:timeout',
        }))
        os.utime(renewed_response, (time.time()-300, time.time()-300))
        self.assertEqual(rpa_probe.probe_status(self.root)['error_code'], 'RPA_PROBE_EXTENSION_RETRY_EXHAUSTED')
        with self.assertRaisesRegex(ValueError, 'RPA_PROBE_RESULT_NOT_RETRYABLE'):
            rpa_probe.prepare_probe_for_consumer(self.root, self.config, self.consumer)
        self.assertEqual(response.read_bytes(), before)

    def test_completed_loading_snapshot_explicit_recheck_preserves_evidence(self):
        import time
        self.create_claim();state=json.loads(self.probe.read_text())
        response=self.request.parent/'rpa_response.json'
        response.write_text(json.dumps({'status':'completed','identity':state['identity'],'execution_id':self.old_id,
            'snapshot':{'page_alerts':[],'url':self.url,'editors':[{'id':'pending-conversation-input','disabled':False}],'buttons':[]}}))
        old=response.read_bytes()
        self.assertEqual(rpa_probe.probe_status(self.root)['error_code'],'CHATGPT_PAGE_LOADING')
        with self.assertRaisesRegex(ValueError,'RPA_PROBE_RESULT_NOT_RETRYABLE'):
            rpa_probe.prepare_probe_for_consumer(self.root,self.config,self.consumer)
        with self.assertRaisesRegex(ValueError,'RPA_PROBE_RECHECK_PLAN_CHANGED'):
            rpa_probe.prepare_probe_for_consumer(self.root,self.config,self.consumer,explicit_recheck_of='a'*32)
        new=rpa_probe.prepare_probe_for_consumer(self.root,self.config,self.consumer,explicit_recheck_of=self.old_id)
        self.assertNotEqual(new['execution_id'],self.old_id);self.assertEqual(response.read_bytes(),old)
        self.assertEqual(new['paid_requests'],0);self.assertIsNone(unresolved_business_tickets(self.root))
        with self.assertRaisesRegex(ValueError,'RPA_PROBE_RECHECK_PLAN_CHANGED'):
            rpa_probe.prepare_probe_for_consumer(self.root,self.config,self.consumer,explicit_recheck_of=self.old_id)
        state=json.loads(self.probe.read_text());ticket=self.root/'rpa/rpa_queue'/(new['execution_id']+'.json')
        claim=json.loads(ticket.read_text());claim['claimed_at']=time.time()
        ticket.with_name(new['execution_id']+'.claim.json').write_text(json.dumps(claim))
        (Path(new['request_path']).parent/'rpa_response.json').write_text(json.dumps({'status':'completed',
          'identity':state['identity'],'execution_id':new['execution_id'],
          'snapshot':{'page_alerts':[],'url':self.url,'editors':[{'tag':'DIV','id':'','role':'textbox','editable':'true','label':'询问 ChatGPT','input_text':'','disabled':False}],'buttons':[]}}))
        self.assertEqual(rpa_probe.probe_status(self.root)['status'],'READY')
        self.assertEqual(response.read_bytes(),old)

    def test_loading_recheck_fails_closed_for_wrong_url_or_challenge(self):
        self.create_claim();state=json.loads(self.probe.read_text())
        response=self.request.parent/'rpa_response.json'
        for snap in ({'url':self.other,'editors':[{'id':'pending-conversation-input'}],'buttons':[]},
                     {'url':self.url,'text':'captcha','editors':[{'id':'pending-conversation-input'}],'buttons':[]}):
            response.write_text(json.dumps({'status':'completed','identity':state['identity'],'execution_id':self.old_id,'snapshot':snap}))
            self.assertNotEqual(rpa_probe.probe_status(self.root).get('error_code'),'CHATGPT_PAGE_LOADING')
            with self.assertRaises(ValueError):
                rpa_probe.prepare_probe_for_consumer(self.root,self.config,self.consumer,explicit_recheck_of=self.old_id)

    def test_loading_recheck_never_initializes_when_identity_state_disappears(self):
        self.ticket.unlink();self.request.unlink();self.probe.unlink()
        self.assertTrue(rpa_probe.probe_is_genuinely_absent(self.root))
        with self.assertRaisesRegex(ValueError,'RPA_PROBE_RECHECK_PLAN_CHANGED'):
            rpa_probe.prepare_probe_for_consumer(self.root,self.config,self.consumer,explicit_recheck_of=self.old_id)
        self.assertFalse(self.probe.exists())

    def test_legacy_completed_snapshot_requires_explicit_unpaid_recheck(self):
        self.create_claim();state=json.loads(self.probe.read_text())
        response=self.request.parent/'rpa_response.json'
        response.write_text(json.dumps({'status':'completed','identity':state['identity'],'execution_id':self.old_id,
          'snapshot':{'url':self.url,'editors':[{'tag':'DIV','id':'','role':'textbox','editable':'true','label':'询问 ChatGPT','input_text':''}]}}))
        before=response.read_bytes()
        self.assertEqual(rpa_probe.probe_status(self.root)['error_code'],'CHATGPT_PROBE_RECHECK_REQUIRED')
        with self.assertRaisesRegex(ValueError,'RPA_PROBE_RESULT_NOT_RETRYABLE'):
            rpa_probe.prepare_probe_for_consumer(self.root,self.config,self.consumer)
        new=rpa_probe.prepare_probe_for_consumer(self.root,self.config,self.consumer,explicit_recheck_of=self.old_id)
        self.assertNotEqual(new['execution_id'],self.old_id);self.assertEqual(new['paid_requests'],0)
        self.assertEqual(response.read_bytes(),before)

    def test_system_page_retry_preserves_evidence_and_is_bounded(self):
        import os, time
        self.create_claim()
        state=json.loads(self.probe.read_text())
        response=self.request.parent/'rpa_response.json'
        response.write_text(json.dumps({'status':'failed','identity':state['identity'], 'execution_id':self.old_id,
            'error':rpa_probe.SYSTEM_PAGE_DEBUGGER_ERROR+' browser stack'}))
        os.utime(response,(time.time()-300,time.time()-300))
        before=response.read_bytes()
        self.assertEqual(rpa_probe.probe_status(self.root)['error_code'],'RPA_PROBE_SYSTEM_PAGE')
        new=rpa_probe.prepare_probe_for_consumer(self.root,self.config,self.consumer)
        self.assertNotEqual(new['execution_id'],self.old_id)
        self.assertEqual(response.read_bytes(),before)
        state=json.loads(self.probe.read_text())
        self.assertEqual(state['system_page_retry_of'],self.old_id)
        ticket=json.loads((self.root/'rpa/rpa_queue'/(new['execution_id']+'.json')).read_text())
        ticket['claimed_at']=time.time()
        (self.root/'rpa/rpa_queue'/(new['execution_id']+'.claim.json')).write_text(json.dumps(ticket))
        new_response=Path(new['request_path']).parent/'rpa_response.json'
        new_response.write_text(json.dumps({'status':'failed','identity':state['identity'],
          'execution_id':new['execution_id'],'error':rpa_probe.SYSTEM_PAGE_DEBUGGER_ERROR+' browser stack'}))
        os.utime(new_response,(time.time()-300,time.time()-300))
        self.assertEqual(rpa_probe.probe_status(self.root)['error_code'],'RPA_PROBE_SYSTEM_PAGE_RETRY_EXHAUSTED')
        with self.assertRaisesRegex(ValueError,'RPA_PROBE_RESULT_NOT_RETRYABLE'):
            rpa_probe.prepare_probe_for_consumer(self.root,self.config,self.consumer)
        self.assertEqual(response.read_bytes(),before)
        # After an explicit new click, one new unpaid ticket is allowed. An
        # old/replayed click cannot create another ticket.
        with self.assertRaisesRegex(ValueError,'RPA_PROBE_RECHECK_PLAN_CHANGED'):
            rpa_probe.prepare_probe_for_consumer(self.root,self.config,self.consumer,explicit_recheck_of=self.old_id)
        recheck=rpa_probe.prepare_probe_for_consumer(self.root,self.config,self.consumer,explicit_recheck_of=new['execution_id'])
        self.assertNotEqual(recheck['execution_id'],new['execution_id'])
        with self.assertRaisesRegex(ValueError,'RPA_PROBE_RECHECK_PLAN_CHANGED'):
            rpa_probe.prepare_probe_for_consumer(self.root,self.config,self.consumer,explicit_recheck_of=new['execution_id'])
        state=json.loads(self.probe.read_text())
        ticket=json.loads((self.root/'rpa/rpa_queue'/(recheck['execution_id']+'.json')).read_text())
        ticket['claimed_at']=time.time()
        (self.root/'rpa/rpa_queue'/(recheck['execution_id']+'.claim.json')).write_text(json.dumps(ticket))
        final=Path(recheck['request_path']).parent/'rpa_response.json'
        final.write_text(json.dumps({'status':'completed','identity':state['identity'],'execution_id':recheck['execution_id'],
            'snapshot':{'page_alerts':[],'url':self.url,'editors':[{'tag':'DIV','id':'','role':'textbox','editable':'true','label':'询问 ChatGPT','input_text':'','disabled':False}],'buttons':[]}}))
        self.assertEqual(rpa_probe.probe_status(self.root)['status'],'READY')
        self.assertEqual(response.read_bytes(),before)
        self.assertTrue(new_response.exists())

    def test_other_code_one_never_retries(self):
        import os, time
        self.create_claim()
        state=json.loads(self.probe.read_text())
        response=self.request.parent/'rpa_response.json'
        response.write_text(json.dumps({'status':'failed','identity':state['identity'],'execution_id':self.old_id,
          'error':'Message:权限失败\nCode:1,StackTrace:'}))
        os.utime(response,(time.time()-300,time.time()-300))
        self.assertNotEqual(rpa_probe.probe_status(self.root)['error_code'],'RPA_PROBE_SYSTEM_PAGE')
        with self.assertRaisesRegex(ValueError,'RPA_PROBE_RESULT_NOT_RETRYABLE'):
            rpa_probe.prepare_probe_for_consumer(self.root,self.config,self.consumer)

    def test_claimed_no_response_stale_renews_preserving_old(self):
        self.create_claim();old_ticket=self.ticket.read_bytes();old_claim=self.claim.read_bytes()
        self.assertEqual(rpa_probe.probe_status(self.root)['error_code'],'RPA_PROBE_STALE')
        new=rpa_probe.prepare_probe_for_consumer(self.root,self.config,self.consumer)
        self.assertNotEqual(new['execution_id'],self.old_id);self.assertEqual(self.ticket.read_bytes(),old_ticket)
        self.assertEqual(self.claim.read_bytes(),old_claim);self.assertTrue(self.request.exists())
        self.assertIsNone(unresolved_business_tickets(self.root))
        claimed=Path(self.actual_legacy_next_request())
        self.assertEqual(claimed,Path(new['request_path']));self.assertNotEqual(claimed,self.request)
        self.assertTrue((self.root/'rpa/rpa_queue'/(new['execution_id']+'.claim.json')).exists())

    def test_completed_response_expired_renews_preserving_evidence(self):
        import os,time
        self.create_claim();d=self.request.parent;state=json.loads(self.probe.read_text())
        response=d/'rpa_response.json';response.write_text(json.dumps({'status':'completed','identity':state['identity'],'execution_id':self.old_id,
           'snapshot':{'page_alerts':[],'url':self.url,'editors':[{'tag':'DIV','id':'','role':'textbox','editable':'true','label':'询问 ChatGPT','input_text':'','disabled':False}],'buttons':[]}}))
        os.utime(response,(time.time()-300,time.time()-300));self.assertEqual(rpa_probe.probe_status(self.root)['error_code'],'RPA_PROBE_STALE')
        old=response.read_bytes();new=rpa_probe.prepare_probe_for_consumer(self.root,self.config,self.consumer)
        self.assertNotEqual(new['execution_id'],self.old_id);self.assertEqual(response.read_bytes(),old)
        self.assertTrue(self.ticket.exists());self.assertTrue(self.claim.exists());self.assertIsNone(unresolved_business_tickets(self.root))

    def test_changed_config_retires_unclaimed_old_ticket_and_targets_new_chat(self):
        before=self.ticket.read_bytes();self.config.write_text('rpa_chatgpt_url: '+self.other+'\n')
        self.assertFalse(rpa_probe.probe_matches_config(self.root,self.config))
        new=rpa_probe.prepare_probe_for_consumer(self.root,self.config,self.consumer)
        self.assertNotEqual(new['execution_id'],self.old_id);self.assertFalse(self.ticket.exists())
        archives=list(self.request.parent.glob('retired-ticket-*.json'));self.assertEqual(len(archives),1);self.assertEqual(archives[0].read_bytes(),before)
        self.assertTrue(rpa_probe.probe_matches_config(self.root,self.config));self.assertIsNone(unresolved_business_tickets(self.root))
        self.assertEqual(Path(self.actual_legacy_next_request()),Path(new['request_path']))

    def test_changed_config_creation_failure_restores_unclaimed_original_ticket(self):
        old=self.ticket.read_bytes();self.config.write_text('rpa_chatgpt_url: '+self.other+'\n')
        with patch.object(rpa_probe,'create_probe',side_effect=OSError('simulated disk failure')):
            with self.assertRaises(OSError):rpa_probe.prepare_probe_for_consumer(self.root,self.config,self.consumer)
        self.assertTrue(self.ticket.exists());self.assertEqual(self.ticket.read_bytes(),old)

    def test_ready_old_chat_does_not_satisfy_changed_config(self):
        self.create_claim();state=json.loads(self.probe.read_text());state['created_at']=__import__('time').time()-1
        self.probe.write_text(json.dumps(state));claim=json.loads(self.claim.read_text());claim['claimed_at']=int(state['created_at'])
        self.claim.write_text(json.dumps(claim));response=self.request.parent/'rpa_response.json'
        response.write_text(json.dumps({'status':'completed','identity':state['identity'],'execution_id':self.old_id,
             'snapshot':{'page_alerts':[],'url':self.url,'editors':[{'tag':'DIV','id':'','role':'textbox','editable':'true','label':'询问 ChatGPT','input_text':'','disabled':False}],'buttons':[]}}))
        self.assertEqual(rpa_probe.probe_status(self.root)['status'],'READY')
        self.config.write_text('rpa_chatgpt_url: '+self.other+'\n');self.assertFalse(rpa_probe.probe_matches_config(self.root,self.config))
        new=rpa_probe.prepare_probe_for_consumer(self.root,self.config,self.consumer)
        self.assertNotEqual(new['execution_id'],self.old_id);self.assertTrue(self.ticket.exists());self.assertTrue(self.claim.exists())
        self.assertTrue(rpa_probe.probe_matches_config(self.root,self.config))

    def test_response_without_claim_is_not_accepted(self):
        (self.request.parent/'rpa_response.json').write_text('{}')
        self.assertEqual(rpa_probe.probe_status(self.root)['error_code'],'RPA_PROBE_EVIDENCE_INVALID')
        with self.assertRaises(ValueError):rpa_probe.prepare_probe_for_consumer(self.root,self.config,self.consumer)

    def test_repair_consumer_prepares_new_probe_before_official_start(self):
        from app.integrations.shadowbot_runtime_repair import APP_ID
        self.create_claim();home=self.root/'home';factory=self.root/'Factory'
        expected=factory/'scripts/shadowbot_factory_task.py';expected.parent.mkdir(parents=True);expected.write_text('safe fixture')
        installed=home/'Library/Application Support/Shadowbot/users/955756821028474882/apps'/APP_ID/'xbot_robot/factory_task.py'
        installed.parent.mkdir(parents=True);installed.write_bytes(expected.read_bytes())
        calls=[]
        def request(method,path,body=None):
            calls.append((method,path))
            if path=='/api/v1/system/state':return {'loggedIn':True,'task':{'running':None,'queueLength':0},'rendererWindows':[]}
            if path=='/api/v1/tasks':
                self.assertNotEqual(rpa_probe.probe_status(self.root)['execution_id'],self.old_id)
                return {'accepted':True}
            return {}
        client=Mock();client.request.side_effect=request
        with patch('app.integrations.shadowbot_runtime_repair.Path.home',return_value=home):
            result=ensure_factory_consumer(self.root,factory,'unit-task',client=client,probe_only=True,
                  prepare_probe=lambda:rpa_probe.prepare_probe_for_consumer(self.root,self.config,self.consumer))
        self.assertTrue(result['started']);self.assertEqual(result['message'].count('未创建付费'),1)
        self.assertEqual(calls,[('GET','/api/v1/system/state'),('POST','/api/v1/tasks')])
        self.assertTrue(self.ticket.exists());self.assertTrue(self.claim.exists())

    def test_running_exact_factory_loop_accepts_new_probe_without_second_start(self):
        from app.integrations.shadowbot_runtime_repair import APP_ID,APP_NAME
        self.create_claim();home=self.root/'home';factory=self.root/'Factory'
        expected=factory/'scripts/shadowbot_factory_task.py';expected.parent.mkdir(parents=True);expected.write_text('safe fixture')
        installed=home/'Library/Application Support/Shadowbot/users/955756821028474882/apps'/APP_ID/'xbot_robot/factory_task.py'
        installed.parent.mkdir(parents=True);installed.write_bytes(expected.read_bytes());calls=[]
        def request(method,path,body=None):
            calls.append((method,path))
            return {'loggedIn':True,'task':{'running':{'appId':APP_ID,'appName':APP_NAME,'taskId':'running'},'queueLength':0}}
        client=Mock();client.request.side_effect=request
        with patch('app.integrations.shadowbot_runtime_repair.Path.home',return_value=home):
            result=ensure_factory_consumer(self.root,factory,'unit-task',client=client,probe_only=True,
                prepare_probe=lambda **kw:rpa_probe.prepare_probe_for_consumer(self.root,self.config,self.consumer,**kw))
        self.assertTrue(result['observe_probe']);self.assertEqual(result['paid_requests'],0)
        new=rpa_probe.probe_status(self.root);self.assertNotEqual(new['execution_id'],self.old_id)
        self.assertEqual(Path(self.actual_legacy_next_request()),Path(new['request_path']))
        self.assertEqual(calls,[('GET','/api/v1/system/state')]);self.assertTrue(self.ticket.exists());self.assertTrue(self.claim.exists())

    def test_running_other_or_unknown_task_never_receives_probe(self):
        calls=[];client=Mock();client.request.return_value={'loggedIn':True,'task':{'running':{'appId':'other','taskId':'other'},'queueLength':0}}
        result=ensure_factory_consumer(self.root,self.root/'Factory','unit-task',client=client,probe_only=True,
                                      prepare_probe=lambda **kw:calls.append(kw))
        self.assertEqual(result['error_code'],'RPA_TASK_ALREADY_RUNNING');self.assertEqual(calls,[])
        self.assertEqual(rpa_probe.probe_status(self.root)['execution_id'],self.old_id)

    def test_running_factory_different_chat_unclaimed_ticket_is_not_retired(self):
        from app.integrations.shadowbot_runtime_repair import APP_ID,APP_NAME
        home=self.root/'home';factory=self.root/'Factory';expected=factory/'scripts/shadowbot_factory_task.py'
        expected.parent.mkdir(parents=True);expected.write_text('safe fixture')
        installed=home/'Library/Application Support/Shadowbot/users/955756821028474882/apps'/APP_ID/'xbot_robot/factory_task.py'
        installed.parent.mkdir(parents=True);installed.write_bytes(expected.read_bytes())
        before=self.ticket.read_bytes();self.config.write_text('rpa_chatgpt_url: '+self.other+'\n')
        client=Mock();client.request.return_value={'loggedIn':True,'task':{'running':{'appId':APP_ID,'appName':APP_NAME,'taskId':'running'},'queueLength':0}}
        with patch('app.integrations.shadowbot_runtime_repair.Path.home',return_value=home):
            result=ensure_factory_consumer(self.root,factory,'unit-task',client=client,probe_only=True,
                prepare_probe=lambda **kw:rpa_probe.prepare_probe_for_consumer(self.root,self.config,self.consumer,**kw))
        self.assertEqual(result['error_code'],'RPA_OLD_CHAT_PROBE_PENDING');self.assertEqual(self.ticket.read_bytes(),before)
        self.assertEqual(rpa_probe.probe_status(self.root)['execution_id'],self.old_id)

    def test_no_probe_first_start_and_corrupt_evidence_are_distinct(self):
        self.ticket.unlink();self.request.unlink();self.probe.unlink()
        self.assertTrue(rpa_probe.probe_is_genuinely_absent(self.root))
        fresh=rpa_probe.prepare_probe_for_consumer(self.root,self.config,self.consumer)
        self.assertEqual(fresh['paid_requests'],0);self.assertTrue(fresh['execution_id']);self.assertTrue(rpa_probe.probe_matches_config(self.root,self.config))
        self.probe.write_text('{bad');self.assertFalse(rpa_probe.probe_is_genuinely_absent(self.root))
        with self.assertRaises(ValueError):rpa_probe.prepare_probe_for_consumer(self.root,self.config,self.consumer)

    def test_symlinked_rpa_root_cannot_redirect_probe_or_consumer(self):
        other=self.root/'separate-storage';other.mkdir();(other/'rpa').symlink_to(self.root/'rpa',target_is_directory=True)
        self.assertEqual(unresolved_business_tickets(other),'RPA_QUEUE_IDENTITY_INVALID')
        self.assertFalse(rpa_probe.probe_is_genuinely_absent(other))
        with self.assertRaises(ValueError):rpa_probe.prepare_probe_for_consumer(other,self.config,self.consumer)

    def test_recent_accepted_start_without_state_is_not_reposted(self):
        from app.integrations.shadowbot_runtime_repair import APP_ID,ShadowbotRejected
        receipt=self.root/'rpa/consumer-repair.json';receipt.write_text(json.dumps({'status':'START_ACCEPTED','app_id':APP_ID,'result':{'accepted':True,'taskId':'old-task'}}))
        calls=[]
        def request(method,path,body=None):
            calls.append((method,path))
            if path=='/api/v1/system/state':return {'loggedIn':True,'task':{'running':None,'queueLength':0}}
            if path=='/api/v1/tasks/old-task':raise ShadowbotRejected('RPA_LOCAL_API_REJECTED_4041')
            raise AssertionError('must not start')
        client=Mock();client.request.side_effect=request
        result=ensure_factory_consumer(self.root,self.root/'Factory','unit-task',client=client,probe_only=True)
        self.assertEqual(result['error_code'],'RPA_START_ACCEPTED_PENDING');self.assertFalse(any(m=='POST' for m,_ in calls))

    def test_old_notfound_accepted_start_requires_second_idle_before_start(self):
        import os,time
        from app.integrations.shadowbot_runtime_repair import APP_ID,ShadowbotRejected
        receipt=self.root/'rpa/consumer-repair.json';receipt.write_text(json.dumps({'status':'START_ACCEPTED','app_id':APP_ID,'result':{'accepted':True,'taskId':'old-task'}}))
        os.utime(receipt,(time.time()-300,time.time()-300));home=self.root/'home';factory=self.root/'Factory'
        expected=factory/'scripts/shadowbot_factory_task.py';expected.parent.mkdir(parents=True);expected.write_text('safe fixture')
        installed=home/'Library/Application Support/Shadowbot/users/955756821028474882/apps'/APP_ID/'xbot_robot/factory_task.py'
        installed.parent.mkdir(parents=True);installed.write_bytes(expected.read_bytes());calls=[]
        def request(method,path,body=None):
            calls.append((method,path))
            if path=='/api/v1/system/state':return {'loggedIn':True,'task':{'running':None,'queueLength':0},'rendererWindows':[]}
            if path=='/api/v1/tasks/old-task':raise ShadowbotRejected('RPA_LOCAL_API_REJECTED_4041')
            if path=='/api/v1/tasks':return {'accepted':True,'taskId':'new-task'}
            raise AssertionError(path)
        client=Mock();client.request.side_effect=request
        with patch('app.integrations.shadowbot_runtime_repair.Path.home',return_value=home):
            result=ensure_factory_consumer(self.root,factory,'unit-task',client=client,probe_only=True)
        self.assertTrue(result['started']);self.assertEqual(sum(1 for m,p in calls if p=='/api/v1/system/state'),2)
        self.assertEqual(sum(1 for m,p in calls if m=='POST' and p=='/api/v1/tasks'),1)

if __name__ == '__main__':unittest.main()
