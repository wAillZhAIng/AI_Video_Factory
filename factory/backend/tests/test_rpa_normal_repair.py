import asyncio
import hashlib
import json
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, AsyncMock, patch
from test_rpa_probe_only_repair import ProbeRenewalTests
from app.integrations.production_service import ProductionService
from app.integrations.shadowbot_runtime_repair import APP_ID, APP_NAME, ensure_factory_consumer
from app.integrations import rpa_probe

class NormalRepairTests(unittest.TestCase):
    setUp=ProbeRenewalTests.setUp
    create_claim=ProbeRenewalTests.create_claim
    actual_legacy_next_request=ProbeRenewalTests.actual_legacy_next_request
    def prepare_service(self, *, running=False):
        self.create_claim()
        (self.root/'shadowbot_chatgpt.py').write_bytes(self.consumer.read_bytes())
        factory=self.root/'Factory';home=self.root/'home'
        source=factory/'scripts/shadowbot_factory_task.py';source.parent.mkdir(parents=True);source.write_text('fixture')
        installed=home/'Library/Application Support/Shadowbot/users/955756821028474882/apps'/APP_ID/'xbot_robot/factory_task.py'
        installed.parent.mkdir(parents=True);installed.write_bytes(source.read_bytes())
        client=Mock();calls=[]
        def api(method,path,body=None):
            calls.append((method,path))
            if path=='/api/v1/system/state': return {'loggedIn':True,'task':{'running':{'appId':APP_ID,'appName':APP_NAME,'taskId':'running'} if running else None,'queueLength':0},'rendererWindows':[]}
            if path=='/api/v1/tasks':
                respond_probe()
                return {'accepted':True,'taskId':'new-task'}
            raise AssertionError(path)
        client.request.side_effect=api
        def respond_probe():
            request_path=Path(self.actual_legacy_next_request());req=json.loads(request_path.read_text())
            assert req['action']=='probe' and req['execution_id']!=self.old_id
            Path(req['response_path']).write_text(json.dumps({'identity':req['identity'],'execution_id':req['execution_id'],
                'status':'completed','snapshot':{'url':self.url,'editors':[{'input_text':''}]}}))
        def handler(storage, unused_factory, task_id, **kw):
            with patch('app.integrations.shadowbot_runtime_repair.Path.home',return_value=home):
                result=ensure_factory_consumer(storage,factory,task_id,client=client,**kw)
            if result.get('observe_probe'): respond_probe()
            return result
        service=ProductionService.__new__(ProductionService)
        service.settings=SimpleNamespace(storage_root=self.root,legacy_video_auto_root=self.root)
        service.readiness=SimpleNamespace(cached=None);service.repository=SimpleNamespace(state=lambda:{'runs':[],'batches':[]})
        service.policy=lambda:{'background_strategy':'chatgpt_rpa'}
        service.rpa_runtime_repair=Mock(side_effect=handler)
        async def check(task_id,*,refresh):
            self.assertFalse(refresh)
            status=rpa_probe.probe_status(self.root)
            return [] if status['status']=='READY' else [{'name':'RPA','status':status['status'],'message':'probe stale'}]
        service._future_background_dependency_checks=AsyncMock(side_effect=check)
        service._external_authorization=Mock(return_value={'ready':True})
        service.continue_task=AsyncMock(return_value={'accepted':True,'status':'QUEUED'})
        service._wait=Mock()
        return service,calls
    def test_ordinary_one_click_renews_claimed_stale_probe(self):
        service,calls=self.prepare_service();old_claim=self.claim.read_bytes()
        plan={'action':'RESTORE_BACKGROUND_DEPENDENCY','prompt_id':'prompt-1'}
        result=asyncio.run(service._apply_repair_plan('unit-task',plan))
        self.assertTrue(result['accepted']);self.assertEqual(self.claim.read_bytes(),old_claim)
        self.assertNotEqual(rpa_probe.probe_status(self.root)['execution_id'],self.old_id)
        self.assertEqual(rpa_probe.probe_status(self.root)['status'],'READY')
        self.assertEqual(calls,[('GET','/api/v1/system/state'),('POST','/api/v1/tasks')])
        self.assertTrue(service.rpa_runtime_repair.call_args.kwargs['probe_only'])
        service.continue_task.assert_awaited_once_with('unit-task',stage='background',prompt_id='prompt-1',explicit=True)
    def test_ordinary_one_click_uses_running_factory_without_second_start(self):
        service,calls=self.prepare_service(running=True)
        result=asyncio.run(service._apply_repair_plan('unit-task',{'action':'RESTORE_BACKGROUND_DEPENDENCY','prompt_id':'prompt-1'}))
        self.assertTrue(result['accepted']);self.assertEqual(calls,[('GET','/api/v1/system/state')])
        self.assertEqual(rpa_probe.probe_status(self.root)['status'],'READY')
        service.continue_task.assert_awaited_once()
    def test_unknown_result_blocks_before_consumer_and_never_continues(self):
        service,calls=self.prepare_service()
        service.repository.state=lambda:{'runs':[{'stage':'background','error_code':'UNKNOWN_EXTERNAL_REQUEST','status':'failed'}],'batches':[]}
        result=asyncio.run(service._apply_repair_plan('unit-task',{'action':'RESTORE_BACKGROUND_DEPENDENCY','prompt_id':'prompt-1'}))
        self.assertEqual(result['error_code'],'UNKNOWN_EXTERNAL_REQUEST');service.rpa_runtime_repair.assert_not_called()
        service.continue_task.assert_not_awaited();self.assertEqual(calls,[])
    def test_bound_download_recovery_with_ready_consumer_continues_same_receipt(self):
        service,calls=self.prepare_service();service.start_lock=asyncio.Lock()
        request=self.root/'bound/background_image_request.json';request.parent.mkdir()
        response=request.parent/'rpa_response.json';identity='a'*64;execution='b'*32
        response.write_text(json.dumps({'identity':identity,'execution_id':execution,'status':'failed'}))
        task={'id':'unit-task','status':'WAITING_MANUAL','context':{'production':{}}}
        run={'id':'bound-run','task_id':'unit-task','stage':'background','status':'failed','error_code':'BACKGROUND_DOWNLOAD_PENDING'}
        service.repository.state=lambda:{'tasks':[task],'runs':[run],'batches':[]}
        proof={'request_path':str(request),'identity':identity,'execution_id':execution,'prompt_id':'prompt-1','handler_fingerprint':'abc','completed':False}
        def permit(_):response.write_text(json.dumps({'identity':identity,'execution_id':execution,'status':'completed'}))
        service._future_background_dependency_checks=AsyncMock(return_value=[])
        with patch('app.integrations.production_service.bound_download_proof',side_effect=[proof,{**proof,'completed':True}]), \
             patch('app.integrations.production_service.permit_bound_download',side_effect=permit) as permitted:
            result=asyncio.run(service._recover_bound_background('unit-task',{'run_id':'bound-run','download_proof':proof}))
        self.assertTrue(result['accepted']);self.assertEqual(result['recovered_execution_id'],execution)
        permitted.assert_called_once();service.rpa_runtime_repair.assert_not_called();self.assertEqual(calls,[])
        service.continue_task.assert_awaited_once_with('unit-task',stage='background',prompt_id='prompt-1',explicit=True)
    def test_bound_download_with_stale_probe_and_pending_ticket_waits_safely(self):
        service,calls=self.prepare_service();service.start_lock=asyncio.Lock()
        directory=self.root/'rpa/backgrounds/unit-task/BG01';directory.mkdir(parents=True)
        request=directory/'background_image_request.json';identity='e'*64;execution='d'*32
        request.write_text(json.dumps({'action':'generate','identity':identity,'execution_id':execution}))
        response=directory/'rpa_response.json';response.write_text(json.dumps({'identity':identity,'execution_id':execution,'status':'failed'}))
        (self.root/'rpa/rpa_queue'/f'{execution}.json').write_text(json.dumps({'execution_id':execution,'identity':identity,'request_path':str(request)}))
        task={'id':'unit-task','status':'WAITING_MANUAL','context':{'production':{}}}
        run={'id':'bound-run','task_id':'unit-task','stage':'background','status':'failed','error_code':'BACKGROUND_DOWNLOAD_PENDING'}
        service.repository.state=lambda:{'tasks':[task],'runs':[run],'batches':[]}
        proof={'request_path':str(request),'identity':identity,'execution_id':execution,'prompt_id':'prompt-1','handler_fingerprint':'abc','completed':False}
        with patch('app.integrations.production_service.bound_download_proof',return_value=proof), \
             patch('app.integrations.production_service.permit_bound_download') as permitted:
            result=asyncio.run(service._recover_bound_background('unit-task',{'run_id':'bound-run','download_proof':proof}))
        self.assertEqual(result['status'],'WAITING_MANUAL');self.assertEqual(result['error_code'],'RPA_BUSINESS_REQUEST_UNCONFIRMED')
        permitted.assert_called_once();self.assertEqual(calls,[]);service.continue_task.assert_not_awaited()
        self.assertEqual(json.loads(response.read_text())['status'],'failed')
    def test_existing_pending_business_blocks_new_consumer_and_no_resubmit(self):
        service,calls=self.prepare_service();directory=self.root/'rpa/backgrounds/unit-task/BG01';directory.mkdir(parents=True)
        execution='d'*32;identity='e'*64;request=directory/'background_image_request.json'
        request.write_text(json.dumps({'action':'generate','execution_id':execution,'identity':identity}))
        (self.root/'rpa/rpa_queue'/f'{execution}.json').write_text(json.dumps({'execution_id':execution,'identity':identity,'request_path':str(request)}))
        result=asyncio.run(service._apply_repair_plan('unit-task',{'action':'RESTORE_BACKGROUND_DEPENDENCY','prompt_id':'prompt-1'}))
        self.assertEqual(result['error_code'],'RPA_BUSINESS_REQUEST_UNCONFIRMED')
        service.continue_task.assert_not_awaited();self.assertEqual(calls,[])
