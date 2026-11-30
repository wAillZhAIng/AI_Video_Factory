import hashlib, json, sys, sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from app.integrations import factory_shadowbot_chatgpt as handler
from app.integrations.background_download_repair import permit_bound_download
from test_factory_rpa_presubmit_recovery import FactoryRPAPresubmitRecoveryTests
from test_background_bound_download import OriginalDownloadProofTests

class SystemPresubmitTests(FactoryRPAPresubmitRecoveryTests):
    def setUp(self):
        legacy_patch=patch.object(handler,'LEGACY_CONSUMER',Path('/Users/xiaoyao/video_auto/shadowbot_chatgpt.py'))
        legacy_patch.start();self.addCleanup(legacy_patch.stop)
        super().setUp()

    def system_failure(self):
        self.response={'identity':self.request['identity'],'execution_id':self.request['execution_id'],'status':'failed',
            'handler_fingerprint':'02c3dc239e21','error':handler.SYSTEM_PAGE_DEBUGGER_ERROR+'\n at ChromiumDebugger'}
        self.write_response(self.response)
        sidecar=json.loads((self.directory/'background_image.json').read_text())
        sidecar.update(status='failed',error=self.response['error'],request_path=str(self.path),execution_mode='manual_workflow')
        (self.directory/'background_image.json').write_text(json.dumps(sidecar))

    def permit(self):
        directory=self.root/'storage/external_budget';directory.mkdir(exist_ok=True)
        key='real-task:cache:BG01';auth='unit-auth'
        (directory/'active.json').write_text(json.dumps({'id':auth,'status':'APPROVED','task_ids':['real-task'],
            'limits':{'background':None},'limit_policy':'UNLIMITED_USER_AUTHORIZED'}))
        ledger=directory/'unit-ledger.json'
        ledger.write_text(json.dumps({'authorization_id':auth,'requests':[{'family':'background','request_key':key,'status':'RESERVED'}]}))
        proof={'request_path':str(self.path),'identity':self.request['identity'],'execution_id':self.request['execution_id'],
            'handler_fingerprint':handler.HANDLER_FINGERPRINT,'system_presubmit':True,'prompt_id':'prompt',
            'source_handler_fingerprint':'02c3dc239e21','reservation_key':key,'reservation_authorization_id':auth,
            'reservation_ledger_sha256':hashlib.sha256(ledger.read_bytes()).hexdigest(),
            'recovery_run_id':'run','recovery_queue_id':'q','recovery_cursor':0,
            'source_response_sha256':hashlib.sha256(Path(self.request['response_path']).read_bytes()).hexdigest()}
        permit_bound_download(proof)
        config=self.root/'config';config.mkdir(exist_ok=True)
        (config/'launcher.local.json').write_text(json.dumps({'database_path':'backend/factory.db'}))
        db=self.root/'backend/factory.db';db.parent.mkdir(exist_ok=True)
        paths={}
        for name in ('source','rgb','alpha','manifest'):
            path=self.root/(name+'.unit');path.write_bytes(('fixture-'+name).encode());paths[name]=path
        hashes={name:hashlib.sha256(path.read_bytes()).hexdigest() for name,path in paths.items()}
        self.unit_source_sha=hashes['source'];self.unit_paths=paths
        with sqlite3.connect(db) as connection:
            connection.executescript('DROP TABLE IF EXISTS tasks; DROP TABLE IF EXISTS processing_runs; DROP TABLE IF EXISTS video_assets; DROP TABLE IF EXISTS reviews; DROP TABLE IF EXISTS production_batches; DROP TABLE IF EXISTS audit_logs; CREATE TABLE tasks(id TEXT,status TEXT,execution_mode TEXT,context TEXT); CREATE TABLE processing_runs(id TEXT,task_id TEXT,stage TEXT,status TEXT,provider TEXT,error_code TEXT); CREATE TABLE video_assets(id TEXT,task_id TEXT,type TEXT,sha256 TEXT,registry_status TEXT,status TEXT,legacy_reference TEXT,storage_path TEXT,external_path TEXT); CREATE TABLE reviews(id TEXT,task_id TEXT,asset_id TEXT,status TEXT); CREATE TABLE production_batches(status TEXT,task_ids TEXT); CREATE TABLE audit_logs(task_id TEXT,action TEXT,entity_id TEXT);')
            item={'task_id':'real-task','source_asset_id':'source','source_sha256':hashes['source'],'person_asset_id':'person','manual_review_id':'review','rgb_sha256':hashes['rgb'],'alpha_sha256':hashes['alpha']}
            intent={'status':'PENDING','run_id':'run','queue_id':'q','cursor':0,'identity':self.request['identity'],
                    'execution_id':self.request['execution_id'],'prompt_id':'prompt','source_response_sha256':proof['source_response_sha256']}
            manual={'review_id':'review','person_asset_id':'person','source_asset_id':'source','source_sha256':hashes['source'],'person_sha256':hashes['rgb'],'alpha_sha256':hashes['alpha'],'manifest_sha256':hashes['manifest']}
            context={'production':{'manual_person_review':manual,'current_person_asset_id':'person','system_background_recovery':intent},
                     'person_serial_queues':[{'id':'q','status':'ACTIVE','cursor':0,'items':[item]}]}
            ref={'source_asset_id':'source','source_sha256':hashes['source'],'alpha_sha256':hashes['alpha'],'manifest_sha256':hashes['manifest'],'alpha_path':str(paths['alpha']),'manifest_path':str(paths['manifest'])}
            connection.execute('INSERT INTO tasks VALUES (?,?,?,?)',('real-task','FAILED','integration',json.dumps(context)))
            connection.execute('INSERT INTO processing_runs VALUES (?,?,?,?,?,?)',('run','real-task','background','failed','BackgroundRPAAdapter','LEGACY_STAGE_FAILED'))
            connection.execute('INSERT INTO video_assets VALUES (?,?,?,?,?,?,?,?,?)',('source','real-task','source',hashes['source'],'registered','approved','{}',str(paths['source']),None))
            connection.execute('INSERT INTO video_assets VALUES (?,?,?,?,?,?,?,?,?)',('person','real-task','person',hashes['rgb'],'registered','approved',json.dumps(ref),str(paths['rgb']),None))
            connection.execute('INSERT INTO reviews VALUES (?,?,?,?)',('review','real-task','person','approved'))
            connection.execute('INSERT INTO audit_logs VALUES (?,?,?)',('real-task','review.approve','review'))

    def test_exact_historical_failure_requires_one_click_permit_and_one_claim(self):
        self.system_failure();before=self.path.read_bytes();old=Path(self.request['response_path']).read_bytes()
        self.assertTrue(handler.system_page_presubmit_recovery(self.path,self.request))
        self.assertEqual(handler.next_request(self.queue),'')
        with self.assertRaisesRegex(RuntimeError,'UNKNOWN_EXTERNAL_REQUEST'):
            handler.main({'request_path':str(self.path)})
        self.permit();self.assertEqual(handler.next_request(self.queue),str(self.path))
        self.assertEqual(handler.next_request(self.queue),'')
        self.assertEqual(self.path.read_bytes(),before);self.assertEqual(Path(self.request['response_path']).read_bytes(),old)
        claim=json.loads(next(self.queue.glob('*.presubmit-recovery.claim.json')).read_text())
        self.assertEqual(claim['action'],'resume_before_submit');self.assertTrue(claim['budget_reservation_reused'])

    def test_missing_forged_or_postsubmit_evidence_is_rejected(self):
        self.system_failure()
        for field,value in [('handler_fingerprint','different000'),('identity','b'*64),('execution_id','b'*32),
                            ('status','completed'),('error','UNKNOWN_EXTERNAL_REQUEST'),('conversation_url',self.request['chatgpt_url']),
                            ('snapshot',{})]:
            self.write_response({**self.response,field:value});self.assertFalse(handler.system_page_presubmit_recovery(self.path,self.request),field)
        self.write_response(self.response)
        for name in ('rpa_ui_state.json','rpa_presubmit_checkpoint.json','rpa_submit_receipt.json','rpa_generated_image.json','chatgpt_background.png','unrecognized.log'):
            p=self.directory/name;p.write_text('evidence');self.assertFalse(handler.system_page_presubmit_recovery(self.path,self.request),name);p.unlink()
        (self.queue/('a'*32+'.claim.json')).write_text(json.dumps({**self.ticket,'identity':'b'*64}))
        self.assertFalse(handler.system_page_presubmit_recovery(self.path,self.request))

    def test_recovery_confirms_page_history_and_draft_before_any_generation(self):
        for draft,count in [('existing draft',0),('',1)]:
            self.system_failure();self.permit()
            self.legacy.generate=Mock(side_effect=AssertionError('must not generate'))
            result,_=self.run_existing(self.page(draft=draft,instructions=count),recovery=True)
            self.assertEqual(result['status'],'failed');self.legacy.generate.assert_not_called()
            for f in self.directory.glob('rpa_response_presubmit_*.json'):f.unlink()
            for name in ('one_click_download_repair.json','rpa_presubmit_checkpoint.json'):
                p=self.directory/name
                if p.exists():p.unlink()

    def test_second_unknown_ticket_blocks_original_before_submit(self):
        self.system_failure();self.permit()
        other=self.root/'storage/rpa/backgrounds/other/BG01';other.mkdir(parents=True)
        request={**self.request,'execution_id':'b'*32,'response_path':str(other/'rpa_response.json'),'download_dir':str(other)}
        path=other/'background_image_request.json';path.write_text(json.dumps(request))
        (other/'background_image.json').write_text((self.directory/'background_image.json').read_text().replace('a'*32,'b'*32))
        (self.queue/('b'*32+'.json')).write_text(json.dumps({'identity':request['identity'],'execution_id':request['execution_id'],'request_path':str(path)}))
        self.legacy.generate=Mock(side_effect=AssertionError('must not generate'))
        result,_=self.run_existing(self.page(),recovery=True)
        self.assertEqual(result['status'],'failed');self.assertIn('UNKNOWN_EXTERNAL_REQUEST',result['error']);self.legacy.generate.assert_not_called()

class SystemOriginalProofTests(OriginalDownloadProofTests):
    def prep(self):
        for n in ('rpa_generated_image.json','rpa_ui_state.json'):(self.directory/n).unlink()
        self.run['error_code']='LEGACY_STAGE_FAILED'
        self.response={'identity':self.request['identity'],'execution_id':self.request['execution_id'],'status':'failed',
            'handler_fingerprint':'02c3dc239e21','error':handler.SYSTEM_PAGE_DEBUGGER_ERROR+'\n at ChromiumDebugger'}
        self.write('rpa_response.json',self.response)
        state=json.loads((self.directory/'background_image.json').read_text())
        state.update(status='failed',error=self.response['error'],request_path=str(self.directory/'background_image_request.json'),execution_mode='manual_workflow')
        self.write('background_image.json',state)
        ident=self.directory.parent.name
        path=self.storage/'external_budget';path.mkdir()
        self.key='unit-task:'+ident+':BG02'
        (path/'unit-ledger.json').write_text(json.dumps({'authorization_id':'unit-auth','requests':[{'family':'background','request_key':self.key,'status':'RESERVED'}]}))

    def test_same_original_reservation_and_context_are_required(self):
        self.prep();proof=self.proof()
        self.assertTrue(proof['system_presubmit']);self.assertEqual(proof['reservation_key'],self.key)
        sidecar=self.directory/'background_image.json';original=sidecar.read_text();bad=json.loads(original);bad['app_id']='other';sidecar.write_text(json.dumps(bad));self.assertIsNone(self.proof());sidecar.write_text(original)
        ledger=self.storage/'external_budget/unit-ledger.json'
        saved=ledger.read_text();ledger.write_text(json.dumps({'authorization_id':'unit-auth','requests':[]}));self.assertIsNone(self.proof())
        ledger.write_text(saved);self.state['prompts'][0]['prompt']='changed';self.assertIsNone(self.proof())
        self.state['prompts'][0]['prompt']=self.job['prompt'];self.request['chatgpt_url']='https://chatgpt.com/c/other';self.write('background_image_request.json',self.request);self.assertIsNone(self.proof())

class SystemRecoveryScannerTests(SystemPresubmitTests):
    def test_scanner_only_exempts_exact_permitted_presubmit_ticket(self):
        from app.integrations.shadowbot_runtime_repair import unresolved_business_tickets
        self.system_failure()
        proof={'request_path':str(self.path),'identity':self.request['identity'],'execution_id':self.request['execution_id'],
            'source_handler_fingerprint':'02c3dc239e21','source_response_sha256':hashlib.sha256(Path(self.request['response_path']).read_bytes()).hexdigest()}
        self.assertEqual(unresolved_business_tickets(self.root/'storage'),'RPA_BUSINESS_REQUEST_UNCONFIRMED')
        self.assertIsNone(unresolved_business_tickets(self.root/'storage',allowed_system_presubmit=proof,require_recovery_permit=False))
        self.assertEqual(unresolved_business_tickets(self.root/'storage',allowed_system_presubmit=proof),'RPA_BUSINESS_REQUEST_UNCONFIRMED')
        self.permit();self.assertIsNone(unresolved_business_tickets(self.root/'storage',allowed_system_presubmit=proof))
        self.assertEqual(unresolved_business_tickets(self.root/'storage',allowed_system_presubmit={**proof,'source_response_sha256':'0'*64}), 'RPA_BUSINESS_REQUEST_UNCONFIRMED')
        other=self.root/'storage/rpa/backgrounds/other/BG01';other.mkdir(parents=True)
        request={**self.request,'execution_id':'b'*32,'response_path':str(other/'rpa_response.json'),'download_dir':str(other)}
        path=other/'background_image_request.json';path.write_text(json.dumps(request))
        (other/'background_image.json').write_text((self.directory/'background_image.json').read_text().replace('a'*32,'b'*32))
        (self.queue/('b'*32+'.json')).write_text(json.dumps({'identity':request['identity'],'execution_id':request['execution_id'],'request_path':str(path)}))
        self.assertEqual(unresolved_business_tickets(self.root/'storage',allowed_system_presubmit=proof),'RPA_BUSINESS_REQUEST_UNCONFIRMED')

    def test_actual_handler_reuses_verified_old_request_after_history_check(self):
        self.system_failure();self.permit();self.assertEqual(handler.next_request(self.queue),str(self.path))
        before=self.path.read_bytes();self.legacy.generate=Mock(return_value={'image':'mock-only'})
        page=self.page()
        with patch.dict(sys.modules,{'xbot':SimpleNamespace(web=SimpleNamespace(get=Mock(return_value=page)))}), \
             patch.object(handler,'_configured_probe_conversation',return_value=True):
            result=handler.main({'request_path':str(self.path)})
        self.assertEqual(result['status'],'failed');self.legacy.generate.assert_not_called()
        self.assertEqual(result['history_observation']['history_complete'],'UNVERIFIED')
        self.assertEqual(self.path.read_bytes(),before)
        self.assertEqual(len(list(self.directory.glob('rpa_response_presubmit_*.json'))),1)
        self.assertFalse((self.directory/'rpa_presubmit_checkpoint.json').exists())

class SystemRepairDispatcherTests(__import__('unittest').IsolatedAsyncioTestCase):
    async def test_user_repair_ignores_unrelated_paused_history_but_reuses_ticket(self):
        import asyncio
        from app.integrations.production_service import ProductionService
        from unittest.mock import AsyncMock
        service=ProductionService.__new__(ProductionService);service.start_lock=asyncio.Lock()
        service._system_presubmit_recovery_unsupported=Mock(return_value=None)  # Identity validation is covered separately.
        task={'id':'task-unit','status':'FAILED','context':{'production':{}}}
        state={'tasks':[task],'runs':[{'id':'run-unit','status':'failed'}], 'audits':[],
               'batches':[{'status':'PAUSED','task_ids':['unrelated-history']}]}
        service.repository=SimpleNamespace(state=lambda:state,mutate=lambda fn:fn(state))
        service.settings=SimpleNamespace(storage_root=Path('/tmp/unit-storage'))
        service._assert_prompt_sync_no_unknown=Mock();service._serial_guard=Mock()
        service._serial_active=Mock(return_value={'id':'queue','cursor':0,'items':[{'task_id':'task-unit','person_asset_id':'p'}]})
        service._serial_member_matches=Mock(return_value=True)
        service._external_authorization=Mock(return_value={'ready':True})
        proof={'completed':False,'system_presubmit':True,'prompt_id':'prompt-unit','execution_id':'a'*32,
               'identity':'b'*64,'request_path':'/tmp/unit-request','handler_fingerprint':'handler',
               'source_handler_fingerprint':'02c3dc239e21','source_response_sha256':'c'*64,
               'reservation_key':'key','reservation_authorization_id':'auth','reservation_ledger_sha256':'d'*64}
        service.rpa_runtime_repair=Mock(return_value={'error_code':'WAIT','message':'test wait'})
        plan={'action':'RECOVER_BOUND_BACKGROUND','run_id':'run-unit','download_proof':proof}
        with patch('app.integrations.production_service.bound_download_proof',return_value=proof), \
             patch('app.integrations.production_service.unresolved_business_tickets',return_value=None), \
             patch('app.integrations.production_service.permit_bound_download') as permit:
            result=await service._recover_bound_background('task-unit',plan)
        self.assertFalse(result['accepted']);permit.assert_called_once()
        sent=permit.call_args.args[0]
        self.assertEqual(sent['recovery_run_id'],'run-unit');self.assertEqual(sent['recovery_queue_id'],'queue')
        self.assertEqual(service.rpa_runtime_repair.call_args.kwargs['expected_business_recovery'],sent)
        self.assertEqual(state['batches'][0]['status'],'PAUSED')

    async def test_other_unknown_prevents_permit_and_consumer(self):
        import asyncio
        from app.integrations.production_service import ProductionService
        service=ProductionService.__new__(ProductionService);service.start_lock=asyncio.Lock()
        service._system_presubmit_recovery_unsupported=Mock(return_value=None)  # Identity validation is covered separately.
        state={'tasks':[{'id':'task-unit','status':'FAILED','context':{'production':{}}}],
               'runs':[{'id':'run-unit','status':'failed'}],'batches':[]}
        service.repository=SimpleNamespace(state=lambda:state);service.settings=SimpleNamespace(storage_root=Path('/tmp/unit-storage'))
        service._assert_prompt_sync_no_unknown=Mock();service._serial_guard=Mock();service._external_authorization=Mock(return_value={'ready':True})
        service.rpa_runtime_repair=Mock()
        proof={'completed':False,'system_presubmit':True,'prompt_id':'prompt-unit','execution_id':'a'*32,
               'identity':'b'*64,'request_path':'/tmp/unit-request','handler_fingerprint':'handler'}
        plan={'action':'RECOVER_BOUND_BACKGROUND','run_id':'run-unit','download_proof':proof}
        with patch('app.integrations.production_service.bound_download_proof',return_value=proof), \
             patch('app.integrations.production_service.unresolved_business_tickets',return_value='RPA_BUSINESS_REQUEST_UNCONFIRMED'), \
             patch('app.integrations.production_service.permit_bound_download') as permit:
            result=await service._recover_bound_background('task-unit',plan)
        self.assertFalse(result['accepted']);self.assertEqual(result['error_code'],'RPA_BUSINESS_REQUEST_UNCONFIRMED')
        permit.assert_not_called();service.rpa_runtime_repair.assert_not_called()

class RecoveryPermissionScopeTests(SystemPresubmitTests):
    def test_presubmit_permit_does_not_authorize_later_send_or_download_recovery(self):
        self.system_failure();self.permit()
        self.assertTrue(handler.download_repair_permitted(self.directory,self.request,expected_action='resume_before_submit'))
        self.assertFalse(handler.download_repair_permitted(self.directory,self.request,expected_action='resume_send_only'))
        self.assertFalse(handler.download_repair_permitted(self.directory,self.request,expected_action='resume_download_only'))
        with patch.object(handler,'send_recovery',return_value=True), \
             patch.object(handler,'presubmit_recovery',return_value=False):
            self.assertEqual(handler.next_request(self.queue),'')

class RecoveryConsumerLifecycleTests(SystemPresubmitTests):
    def test_previous_accepted_start_must_be_terminal_before_business_recovery(self):
        from app.integrations.shadowbot_runtime_repair import ensure_factory_consumer,APP_ID
        self.system_failure();self.permit()
        proof={'request_path':str(self.path),'identity':self.request['identity'],'execution_id':self.request['execution_id'],
            'source_handler_fingerprint':'02c3dc239e21','source_response_sha256':hashlib.sha256(Path(self.request['response_path']).read_bytes()).hexdigest()}
        receipt=self.root/'storage/rpa/consumer-repair.json'
        receipt.write_text(json.dumps({'status':'START_ACCEPTED','app_id':APP_ID,'result':{'accepted':True,'taskId':'prior-task'}}))
        client=Mock()
        def api(method,path,body=None):
            if path=='/api/v1/system/state':return {'loggedIn':True,'task':{'running':None,'queueLength':0}}
            if path=='/api/v1/tasks/prior-task':return {'taskId':'prior-task','appId':APP_ID,'status':'running'}
            raise AssertionError('must not submit a new task')
        client.request.side_effect=api
        result=ensure_factory_consumer(self.root/'storage',self.root,'real-task',client=client,expected_business_recovery=proof)
        self.assertEqual(result['error_code'],'RPA_START_ACCEPTED_PENDING')
        self.assertFalse(any(call.args[0]=='POST' for call in client.request.call_args_list))

class CompletedSystemRecoveryTests(SystemOriginalProofTests):
    def test_completed_image_remains_bound_to_archived_historical_failure(self):
        self.prep()
        old=(self.directory/'rpa_response.json').read_bytes()
        (self.directory/('rpa_response_presubmit_'+hashlib.sha256(old).hexdigest()[:16]+'.json')).write_bytes(old)
        self.write('rpa_generated_image.json',self.generated)
        self.write('one_click_download_repair.json',{'identity':self.request['identity'],'execution_id':self.request['execution_id'],
            'action':'resume_before_submit','paid_requests':0,'handler_fingerprint':'newhandler','source_handler_fingerprint':'02c3dc239e21',
            'source_response_sha256':hashlib.sha256(old).hexdigest()})
        self.write('rpa_presubmit_checkpoint.json',{'identity':self.request['identity'],'execution_id':self.request['execution_id'],
            'status':'verified_not_submitted','instruction_count':0})
        self.write('rpa_submit_receipt.json',{'identity':self.request['identity'],'execution_id':self.request['execution_id'],'status':'acknowledged'})
        image=self.directory/'chatgpt_background.png';image.write_bytes(b'original image')
        self.write('rpa_response.json',{'identity':self.request['identity'],'execution_id':self.request['execution_id'],
            'status':'completed','image':str(image),'image_sha256':hashlib.sha256(image.read_bytes()).hexdigest(),
            'handler_fingerprint':'newhandler','recovery':'before_submit','budget_reservation_reused':True})
        proof=self.proof();self.assertTrue(proof['completed']);self.assertTrue(proof['system_recovery_completed'])
        archive=next(self.directory.glob('rpa_response_presubmit_*.json'))
        changed=json.loads(archive.read_text());changed['handler_fingerprint']='forged';archive.write_text(json.dumps(changed))
        self.assertIsNone(self.proof())

class CompletedSystemDispatcherTests(__import__('unittest').IsolatedAsyncioTestCase):
    async def test_verified_original_image_can_continue_without_resuming_paused_history(self):
        import asyncio
        from app.integrations.production_service import ProductionService
        from unittest.mock import AsyncMock
        service=ProductionService.__new__(ProductionService);service.start_lock=asyncio.Lock()
        state={'tasks':[{'id':'task-unit','status':'FAILED','context':{'production':{}}}],
               'runs':[{'id':'run-unit','status':'failed'}],
               'batches':[{'id':'paused-other','status':'PAUSED','task_ids':['other']} ]}
        service.repository=SimpleNamespace(state=lambda:state);service.settings=SimpleNamespace(storage_root=Path('/tmp/unit-storage'))
        service._assert_prompt_sync_no_unknown=Mock();service._serial_guard=Mock();service._external_authorization=Mock(return_value={'ready':True})
        service._serial_active=Mock(return_value={'id':'queue-original','cursor':0,'items':[{'task_id':'task-unit'}]})
        service.continue_task=AsyncMock(return_value={'accepted':True,'batch_id':'batch-unit'})
        proof={'completed':True,'system_recovery_completed':True,'prompt_id':'prompt-unit','execution_id':'a'*32,
               'identity':'b'*64,'request_path':'/tmp/unit-request','handler_fingerprint':'handler',
               'image_sha256':'c'*64,'response_sha256':'d'*64}
        plan={'action':'RECOVER_BOUND_BACKGROUND','run_id':'run-unit','download_proof':proof}
        with patch('app.integrations.production_service.bound_download_proof',return_value=proof), \
             patch('app.integrations.production_service.permit_bound_download') as permit:
            result=await service._recover_bound_background('task-unit',plan)
        self.assertTrue(result['accepted']);self.assertEqual(result['recovered_execution_id'],'a'*32)
        self.assertEqual(service.continue_task.await_args.kwargs['verified_bound_background']['queue_id'],'queue-original')
        permit.assert_not_called();self.assertEqual(state['batches'][0]['status'],'PAUSED')

from test_prompt_sync_priority_repair import PromptSyncPriorityTests
from types import MethodType
class RecoveredBackgroundContinuationTests(PromptSyncPriorityTests):
    async def test_actual_sqlite_queue_uses_verified_image_and_keeps_unrelated_pause(self):
        import asyncio
        from app.integrations.production_service import ProductionService
        from app.domain import find
        await self.ready_sync()
        self.service._serial_guard=Mock();self.service._external_authorization_hold=Mock(return_value=None)
        self.service._first_review_approved=Mock(return_value=False);self.service._assert_prompt_sync_no_unknown=Mock()
        self.service.policy=Mock(return_value={'auto_advance':True});self.service.start_lock=asyncio.Lock()
        self.service.continue_task=MethodType(ProductionService.continue_task,self.service)
        def history(s):
            b=next(b for b in s['batches'] if b['id']=='paused-original')
            b['task_ids']=['unrelated-history'];b['items']=[{'task_id':'unrelated-history','status':'PAUSED','stage':'prompt'}]
        self.repo.mutate(history)
        proof={'completed':True,'system_recovery_completed':True,'identity':'i','execution_id':'e','prompt_id':'p',
               'image_sha256':'sha','response_sha256':'rsha','queue_id':'queue-sync','cursor':0,'run_id':self.run_id}
        self.repo.mutate(lambda s: next(t for t in s['tasks'] if t['id']==self.task_id)['context']['production'].update(
            system_background_recovery={**{k:proof[k] for k in ('run_id','queue_id','cursor','identity','execution_id','prompt_id')},'status':'PENDING'}))
        with patch('app.integrations.production_service.unresolved_business_tickets',return_value=None), \
             patch('app.integrations.production_service.bound_download_proof',return_value=proof):
            result=await self.service.continue_task(self.task_id,stage='background',prompt_id='p',explicit=True,verified_bound_background=proof)
        self.assertTrue(result['accepted']);st=self.repo.state()
        self.assertEqual(find(st,'tasks',self.task_id)['context']['production']['requested_prompt_id'],'p')
        self.assertEqual(find(st,'tasks',self.task_id)['context']['production']['system_background_recovery']['status'],'CONSUMED')
        self.assertEqual(next(b for b in st['batches'] if b['id']=='paused-original')['status'],'PAUSED')
        self.assertEqual(find(st,'runs',self.run_id)['error_code'],'TENCENT_SYNC_UNCONFIRMED')
        from fastapi import HTTPException
        with patch('app.integrations.production_service.unresolved_business_tickets',return_value=None), \
             patch('app.integrations.production_service.bound_download_proof',return_value=proof):
            with self.assertRaises(HTTPException):
                await self.service.continue_task(self.task_id,stage='background',prompt_id='p',explicit=True,verified_bound_background=proof)
        self.assertEqual(len(self.repo.state()['batches']),len(st['batches']))

    async def test_late_unknown_result_blocks_commit_of_recovered_background(self):
        import asyncio
        from app.integrations.production_service import ProductionService
        from fastapi import HTTPException
        await self.ready_sync();self.service._serial_guard=Mock();self.service._external_authorization_hold=Mock(return_value=None)
        self.service._first_review_approved=Mock(return_value=False);self.service.policy=Mock(return_value={'auto_advance':True})
        self.service.start_lock=asyncio.Lock();self.service.continue_task=MethodType(ProductionService.continue_task,self.service)
        self.service._assert_prompt_sync_no_unknown=Mock(side_effect=[None,HTTPException(409,'UNKNOWN_EXTERNAL_RESULT')])
        proof={'completed':True,'system_recovery_completed':True,'identity':'i','execution_id':'e','prompt_id':'p',
               'image_sha256':'sha','response_sha256':'rsha','queue_id':'queue-sync','cursor':0,'run_id':self.run_id}
        self.repo.mutate(lambda s: next(t for t in s['tasks'] if t['id']==self.task_id)['context']['production'].update(
            system_background_recovery={**{k:proof[k] for k in ('run_id','queue_id','cursor','identity','execution_id','prompt_id')},'status':'PENDING'}))
        before=self.repo.state()
        with patch('app.integrations.production_service.unresolved_business_tickets',return_value=None), \
             patch('app.integrations.production_service.bound_download_proof',return_value=proof):
            with self.assertRaises(HTTPException):
                await self.service.continue_task(self.task_id,stage='background',prompt_id='p',explicit=True,verified_bound_background=proof)
        self.assertEqual(before['batches'],self.repo.state()['batches'])

class SendBoundaryTests(SystemPresubmitTests):
    def test_deleted_or_replaced_permit_late_unknown_and_revoked_budget_never_click(self):
        configured=patch.object(handler,'_configured_probe_conversation',return_value=True)
        configured.start();self.addCleanup(configured.stop)
        self.system_failure();self.permit();permit=self.directory/'one_click_download_repair.json';original=permit.read_bytes()
        active=self.root/'storage/external_budget/active.json';active_bytes=active.read_bytes()
        page=Mock();page.get_url.return_value=self.request['chatgpt_url']
        snapshot={'url':self.request['chatgpt_url'],'text':'','editors':[{'tag':'DIV','id':'','role':'textbox','editable':'true',
            'label':'询问 ChatGPT','input_text':self.request['instruction']}], 'buttons':[],
            'marked_controls':[{'marker':'send','visible':True,'disabled':False}]}
        evidence={'url':self.request['chatgpt_url'],'turn_count':2,'turn_keys':['old'],'instruction_count':0}
        page.execute_javascript.side_effect=lambda script,argument=None: json.dumps(
            evidence if script==handler.CHECK_UNSUBMITTED else {'viewer_open':False} if script==handler.VERIFY_VIEWER
            else [] if script==handler.PROBE_VISIBLE_ALERTS else snapshot)
        button=Mock();sender=handler.ConfirmedSend(page,button,self.legacy,self.request,system_recovery=True)
        for kind in ('deleted','replaced','unknown','revoked','orphan'):
            permit.write_bytes(original);active.write_bytes(active_bytes)
            extra=None
            if kind=='deleted':permit.unlink()
            if kind=='replaced':permit.write_text(json.dumps({'action':'resume_before_submit','identity':'forged'}))
            if kind=='revoked':active.write_text(json.dumps({'id':'unit-auth','status':'REVOKED'}))
            if kind=='orphan':
                extra=self.queue/('b'*32+'.claim.json');extra.write_text('{}')
            if kind=='unknown':
                other=self.root/'storage/rpa/backgrounds/other/BG01';other.mkdir(parents=True,exist_ok=True)
                req={**self.request,'execution_id':'b'*32,'response_path':str(other/'rpa_response.json'),'download_dir':str(other)}
                path=other/'background_image_request.json';path.write_text(json.dumps(req))
                (other/'background_image.json').write_text((self.directory/'background_image.json').read_text().replace('a'*32,'b'*32))
                extra=self.queue/('b'*32+'.json');extra.write_text(json.dumps({'identity':req['identity'],'execution_id':req['execution_id'],'request_path':str(path)}))
            with self.subTest(kind=kind), self.assertRaisesRegex(RuntimeError,'UNKNOWN_EXTERNAL_REQUEST'):
                sender.click()
            if extra:extra.unlink()
            button.click.assert_not_called()

    def test_page_changes_during_slow_db_validation_never_click(self):
        self.system_failure();self.permit()
        for kind in ('draft','url','history','turn_keys','control','alert'):
            with self.subTest(kind=kind):
                page=Mock();page.get_url.return_value=self.request['chatgpt_url']
                snapshot={'url':self.request['chatgpt_url'],'text':'','editors':[{'tag':'DIV','id':'','role':'textbox','editable':'true',
                    'label':'询问 ChatGPT','input_text':self.request['instruction']}], 'buttons':[],
                    'marked_controls':[{'marker':'send','visible':True,'disabled':False}]}
                evidence={'url':self.request['chatgpt_url'],'turn_count':2,'turn_keys':['old'],'instruction_count':0};alerts=[]
                page.execute_javascript.side_effect=lambda script,argument=None: json.dumps(evidence if script==handler.CHECK_UNSUBMITTED else {'viewer_open':False} if script==handler.VERIFY_VIEWER else alerts if script==handler.PROBE_VISIBLE_ALERTS else snapshot)
                button=Mock();sender=handler.ConfirmedSend(page,button,self.legacy,self.request,system_recovery=True)
                def late_change(*args):
                    if kind=='draft':snapshot['editors'][0]['input_text']='other'
                    if kind=='url':page.get_url.return_value='https://chatgpt.com/c/aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
                    if kind=='history':evidence['instruction_count']=1
                    if kind=='turn_keys':evidence['turn_keys']=['new']
                    if kind=='control':snapshot['marked_controls'][0]['disabled']=True
                    if kind=='alert':alerts.append('please sign in')
                    return True
                with patch.object(handler,'_configured_probe_conversation',return_value=True), patch.object(handler,'_system_recovery_db_valid',side_effect=late_change):
                    with self.assertRaises(RuntimeError):sender.click()
                button.click.assert_not_called()
                self.assertFalse((self.directory/'rpa_submit_receipt.json').exists())

    def test_prior_handler_claim_blocks_new_handler_claim(self):
        self.system_failure();self.permit()
        prior=self.queue/('a'*32+'.presubmit-recovery-123456789abc.claim.json')
        prior.write_text(json.dumps({**self.ticket,'action':'resume_before_submit','handler_fingerprint':'123456789abc','paid_requests':0}))
        self.assertEqual(handler.next_request(self.queue),'')
        self.assertFalse((self.queue/('a'*32+'.presubmit-recovery.claim.json')).exists())

class RecoveryWatcherTests(__import__('unittest').IsolatedAsyncioTestCase):
    async def test_completed_original_is_consumed_once_and_restart_never_resends(self):
        from app.integrations.production_service import ProductionService
        from unittest.mock import AsyncMock
        intent={'status':'PENDING','run_id':'run','queue_id':'q','cursor':0,'identity':'i','execution_id':'e','prompt_id':'p'}
        task={'id':'t','context':{'production':{'system_background_recovery':intent}}}
        state={'tasks':[task],'runs':[{'id':'run','task_id':'t'}]}
        service=ProductionService.__new__(ProductionService);service.repository=SimpleNamespace(state=lambda:state)
        service.settings=SimpleNamespace();service.launch=AsyncMock()
        async def continue_once(*args,**kwargs):
            intent.update(status='CONSUMED',batch_id='b')
            return {'accepted':True,'batch_id':'b'}
        service.continue_task=AsyncMock(side_effect=continue_once)
        proof={'completed':True,'system_recovery_completed':True,'identity':'i','execution_id':'e','prompt_id':'p','image_sha256':'sha','response_sha256':'rsha'}
        with patch('app.integrations.production_service.bound_download_proof',return_value=proof), \
             patch('app.integrations.production_service.permit_bound_download') as permit:
            await service._resume_completed_system_backgrounds()
            await service._resume_completed_system_backgrounds()
        self.assertEqual(service.continue_task.await_count,1);service.launch.assert_awaited_once_with('b');permit.assert_not_called()

    async def test_unconfirmed_or_changed_original_never_continues(self):
        from app.integrations.production_service import ProductionService
        from unittest.mock import AsyncMock
        intent={'status':'PENDING','run_id':'run','queue_id':'q','cursor':0,'identity':'i','execution_id':'e','prompt_id':'p'}
        task={'id':'t','context':{'production':{'system_background_recovery':intent}}}
        state={'tasks':[task],'runs':[{'id':'run','task_id':'t'}]}
        service=ProductionService.__new__(ProductionService);service.repository=SimpleNamespace(state=lambda:state)
        service.settings=SimpleNamespace();service.launch=AsyncMock();service.continue_task=AsyncMock()
        for proof in (None,{'completed':False}, {'completed':True,'system_recovery_completed':True,'identity':'forged','execution_id':'e','prompt_id':'p'}):
            with patch('app.integrations.production_service.bound_download_proof',return_value=proof):
                await service._resume_completed_system_backgrounds()
        service.continue_task.assert_not_awaited();service.launch.assert_not_awaited();self.assertEqual(intent['status'],'PENDING')

class LateUnknownDuringProofTests(__import__('unittest').IsolatedAsyncioTestCase):
    async def test_unknown_appearing_during_slow_media_proof_prevents_permit(self):
        import asyncio, copy
        from app.integrations.production_service import ProductionService
        service=ProductionService.__new__(ProductionService);service.start_lock=asyncio.Lock()
        service._system_presubmit_recovery_unsupported=Mock(return_value=None)  # Identity validation is covered separately.
        task={'id':'task-unit','status':'FAILED','context':{'production':{}}}
        clean={'tasks':[task],'runs':[{'id':'run-unit','status':'failed'}], 'batches':[]}
        late=copy.deepcopy(clean);late['runs'].append({'id':'foreign','task_id':'other','stage':'background','status':'failed','error_code':'UNKNOWN_EXTERNAL_REQUEST'})
        service.repository=SimpleNamespace(state=Mock(side_effect=[clean,late]))
        service.settings=SimpleNamespace(storage_root=Path('/tmp/unit-storage'))
        service._assert_prompt_sync_no_unknown=Mock();service._serial_guard=Mock();service._serial_member_matches=Mock(return_value=True)
        service._serial_active=Mock(return_value={'id':'q','cursor':0,'items':[{'task_id':'task-unit','person_asset_id':'p'}]})
        service._external_authorization=Mock(return_value={'ready':True})
        proof={'completed':False,'system_presubmit':True,'prompt_id':'p','execution_id':'e','identity':'i','request_path':'/tmp/unit',
               'handler_fingerprint':'handler','source_handler_fingerprint':'02c3dc239e21','source_response_sha256':'sha',
               'reservation_key':'key','reservation_authorization_id':'auth','reservation_ledger_sha256':'ledger'}
        with patch('app.integrations.production_service.bound_download_proof',return_value=proof), \
             patch('app.integrations.production_service.unresolved_business_tickets',return_value=None), \
             patch('app.integrations.production_service.permit_bound_download') as permit:
            result=await service._recover_bound_background('task-unit',{'run_id':'run-unit','download_proof':proof})
        self.assertEqual(result['error_code'],'BACKGROUND_RECOVERY_STATE_CHANGED');permit.assert_not_called()

class FixedConversationBoundaryTests(SendBoundaryTests):
    def test_fixed_config_change_blocks_before_inserting_any_instruction(self):
        self.system_failure();self.permit();page=self.page()
        wrapped=handler.ExistingConversation(page,self.legacy,self.request,system_recovery=True)
        with patch.object(handler,'_configured_probe_conversation',return_value=False):
            with self.assertRaisesRegex(RuntimeError,'UNKNOWN_EXTERNAL_REQUEST'):
                wrapped.execute_javascript(self.legacy.INSERT_TEXT,argument='unimportant')
        page.execute_javascript.assert_not_called()

class DatabaseAndSidecarBoundaryTests(SystemPresubmitTests):
    def test_unknown_database_and_cloud_states_fail_closed(self):
        self.system_failure();self.permit();db=self.root/'backend/factory.db'
        self.assertTrue(handler._system_recovery_db_valid(self.path,self.request))
        with sqlite3.connect(db) as c:
            c.execute('INSERT INTO tasks VALUES (?,?,?,?)',('other','QUARANTINED','integration','{}'))
            c.execute('INSERT INTO processing_runs VALUES (?,?,?,?,?,?)',('old','other','collector','failed','LegacyCollectorAdapter','UNKNOWN_EXTERNAL_REQUEST'))
        self.assertTrue(handler._system_recovery_db_valid(self.path,self.request))
        with sqlite3.connect(db) as c:
            c.execute('INSERT INTO processing_runs VALUES (?,?,?,?,?,?)',('unknown','other','background','failed','BackgroundRPAAdapter','UNKNOWN_EXTERNAL_REQUEST'))
        self.assertFalse(handler._system_recovery_db_valid(self.path,self.request))
        with sqlite3.connect(db) as c:
            c.execute('DELETE FROM processing_runs WHERE id=?',('unknown',))
            context=json.loads(c.execute('SELECT context FROM tasks WHERE id=?',('real-task',)).fetchone()[0])
            context['post_pixel_hand_reviews']=[{'status':'OUTCOME_UNKNOWN','identity':{'source_sha256':self.unit_source_sha,'review_identity':{'provider':'cloud'}}}]
            c.execute('UPDATE tasks SET context=? WHERE id=?',(json.dumps(context),'real-task'))
        self.assertFalse(handler._system_recovery_db_valid(self.path,self.request))
        db.unlink();self.assertFalse(handler._system_recovery_db_valid(self.path,self.request))

    def test_finite_limit_reduction_rejects_existing_reservation(self):
        self.system_failure();self.permit();active=self.root/'storage/external_budget/active.json'
        data=json.loads(active.read_text());data['limits']['background']=0;active.write_text(json.dumps(data))
        self.assertFalse(handler._system_recovery_budget_valid(self.path,self.request))
        data['limits']['background']=1;active.write_text(json.dumps(data))
        self.assertTrue(handler._system_recovery_budget_valid(self.path,self.request))

    def test_conflicting_or_missing_sidecar_cannot_be_proven_presubmit(self):
        self.system_failure();sidecar=self.directory/'background_image.json';original=json.loads(sidecar.read_text())
        for field,value in [('status','UNKNOWN'),('error','different'),('request_path','/tmp/other'),('identity','wrong'),('execution_id','wrong'),('instruction','wrong'),('execution_mode','other')]:
            sidecar.write_text(json.dumps({**original,field:value}))
            self.assertFalse(handler.system_page_presubmit_recovery(self.path,self.request))
        sidecar.write_text(json.dumps({k:v for k,v in original.items() if k!='status'}))
        self.assertFalse(handler.system_page_presubmit_recovery(self.path,self.request))

    def test_person_media_review_and_pause_changes_fail_closed(self):
        self.system_failure();self.permit();db=self.root/'backend/factory.db'
        valid=lambda: handler._system_recovery_db_valid(self.path,self.request)
        self.assertTrue(valid())
        with sqlite3.connect(db) as c:c.execute("UPDATE video_assets SET status='rejected' WHERE id='person'")
        self.assertFalse(valid())
        with sqlite3.connect(db) as c:c.execute("UPDATE video_assets SET status='approved' WHERE id='person'")
        for path in self.unit_paths.values():
            old=path.read_bytes();path.write_bytes(b'changed');self.assertFalse(valid());path.write_bytes(old)
        with sqlite3.connect(db) as c:c.execute('INSERT INTO production_batches VALUES (?,?)',('PAUSED',json.dumps(['unrelated'])))
        self.assertTrue(valid())
        with sqlite3.connect(db) as c:c.execute('INSERT INTO production_batches VALUES (?,?)',('PAUSED',json.dumps(['real-task'])))
        self.assertFalse(valid())
        with sqlite3.connect(db) as c:c.execute('DELETE FROM production_batches WHERE task_ids=?',(json.dumps(['real-task']),))
        with sqlite3.connect(db) as c:c.execute('DELETE FROM audit_logs')
        self.assertFalse(valid())
