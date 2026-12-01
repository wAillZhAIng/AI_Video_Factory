"""Late image lookup is tied to its ACK, old reservation and one-click claim.

All files and web responses here are isolated test fixtures; no browser/provider.
"""
import copy
import asyncio
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path
import unittest
from unittest.mock import patch
from unittest.mock import AsyncMock
from unittest.mock import Mock
from types import SimpleNamespace

from app.integrations import factory_shadowbot_chatgpt as desktop
from app.integrations.background_download_repair import bound_download_proof, permit_bound_download
import test_background_bound_download as fixtures

FRAME_ERROR = ('Message:executeFunc : runtime error occured. tabId 123 frameId 0, '
               'error message: Frame with ID 0 is showing error page\nCode:1,StackTrace:')


class LateBoundDownloadTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.OriginalDownloadProofTests('runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.directory = self.fixture.directory
        self.request = self.fixture.request
        self.request_path = self.directory/'background_image_request.json'
        self.queue = self.fixture.storage/'rpa/rpa_queue'
        self.fixture.run['error_code'] = 'UNKNOWN_EXTERNAL_REQUEST'
        (self.directory/'rpa_generated_image.json').unlink()
        self.write('rpa_response.json', {**self.fixture.response, 'recovery':'download_only', 'paid_requests':0,
            'handler_fingerprint':desktop.HANDLER_FINGERPRINT, 'error':desktop.IDENTITY_UNCONFIRMED+': no image yet'})
        self.write('rpa_response_'+self.request['execution_id']+'_download_control_failed.json', {
            **self.fixture.response, 'error':desktop.IMAGE_TIMEOUT+': preserve original submission'})
        self.write('rpa_ui_state.json', {'identity':self.request['identity'], 'execution_id':self.request['execution_id'],
            'status':'submitted', 'conversation_url':self.request['chatgpt_url']})
        self.write('rpa_submit_receipt.json', {'identity':self.request['identity'], 'execution_id':self.request['execution_id'],
            'conversation_url':self.request['chatgpt_url'], 'status':'acknowledged',
            'baseline_turn_keys':['older-user','older-assistant'], 'prompt_turn_key':'original-user-turn'})
        self.write('rpa_presubmit_checkpoint.json', {'identity':self.request['identity'], 'execution_id':self.request['execution_id'],
            'url':self.request['chatgpt_url'], 'status':'verified_not_submitted', 'instruction_count':0,
            'turn_keys':['older-user','older-assistant']})
        ticket = json.loads((self.queue/(self.request['execution_id']+'.claim.json')).read_text())
        self.recovery_claim = self.queue/(self.request['execution_id']+'.download-recovery.claim.json')
        self.recovery_claim.write_text(json.dumps({**ticket,'action':'resume_download_only','paid_requests':0}))
        self.ledger = self.fixture.storage/'external_budget/original-authorization.json'
        self.ledger.parent.mkdir()
        key = 'unit-task:'+self.directory.parent.name+':BG02'
        self.ledger.write_text(json.dumps({'authorization_id':'original-authorization', 'requests':[
            {'family':'background','request_key':key,'status':'RESERVED'}]}))

    def write(self, name, value):
        (self.directory/name).write_text(json.dumps(value))

    def proof(self):
        return bound_download_proof(self.fixture.settings, self.fixture.state, self.fixture.task, self.fixture.run)

    def seed_acknowledged_frame_error(self):
        (self.directory/('rpa_response_'+self.request['execution_id']+'_download_control_failed.json')).unlink()
        self.recovery_claim.unlink()
        self.write('rpa_response.json', {**self.fixture.response,
            'conversation_url':self.request['chatgpt_url'], 'error':FRAME_ERROR})
        self.fixture.run.update(error_code='LEGACY_STAGE_FAILED', error_message=FRAME_ERROR)

    def test_acknowledged_browser_frame_repair_reopens_exact_chat_and_exports_without_sending(self):
        self.seed_acknowledged_frame_error()
        original = (self.directory/'rpa_response.json').read_bytes()
        proof = self.proof()
        self.assertTrue(proof['acknowledged_browser_frame_error'])
        self.assertFalse(desktop.next_request(str(self.queue)))
        permit_bound_download(proof)
        from app.integrations.shadowbot_runtime_repair import unresolved_business_tickets
        self.assertIsNone(unresolved_business_tickets(self.fixture.storage, allowed_system_presubmit=proof))
        self.assertEqual(desktop.next_request(str(self.queue)), str(self.request_path))
        self.assertFalse(desktop.next_request(str(self.queue)))
        self.assertTrue((self.queue/(self.request['execution_id']+desktop.ACK_FRAME_CLAIM_SUFFIX)).is_file())
        evidence = {**self.fixture.generated, 'candidate_count':1, 'prompt_turn_key':proof['prompt_turn_key'],
                    'turn_key':'original-assistant-turn', 'viewer_open':False}
        def script(source, **kw):
            if source == desktop.BIND_IMAGE:
                self.assertEqual(json.loads(kw['argument'])['expected_prompt_turn_key'],proof['prompt_turn_key'])
                return json.dumps(evidence)
            return '{}'
        image = self.directory/'chatgpt_background.png'
        def export(*_):
            image.write_bytes(b'unit-image')
            return {'image':str(image), 'image_sha256':hashlib.sha256(image.read_bytes()).hexdigest(),
                    'conversation_url':self.request['chatgpt_url']}
        page=SimpleNamespace(execute_javascript=script,get_url=lambda:self.request['chatgpt_url'])
        attached=Mock(return_value=page)
        legacy=SimpleNamespace(control=Mock(),download_image=Mock(),check_conversation=Mock(),
            fixed_chat_url=lambda value:value,save_response=lambda path,data:Path(path).write_text(json.dumps(data)))
        with patch.dict(sys.modules,{'xbot':SimpleNamespace(web=SimpleNamespace(get=attached))}), \
             patch.object(desktop,'legacy_consumer',return_value=legacy), \
             patch.object(desktop,'_configured_probe_conversation',return_value=True), \
             patch.object(desktop,'download_to_job',side_effect=export), \
             patch.object(desktop,'run_existing_conversation',side_effect=AssertionError('must not submit')):
            result=desktop.main({'request_path':str(self.request_path)})
        attached.assert_called_once()
        self.assertTrue(attached.call_args.kwargs['open_page'])
        self.assertEqual(attached.call_args.kwargs['page_url'],self.request['chatgpt_url'])
        self.assertEqual(result['status'],'completed')
        self.assertEqual(result['paid_requests'],0)
        self.assertTrue(self.proof()['completed'])
        self.assertEqual((self.directory/('rpa_response_'+self.request['execution_id']+'_download_control_failed.json')).read_bytes(),original)

    def test_frame_error_without_ack_cannot_be_claimed_even_with_old_permit(self):
        self.seed_acknowledged_frame_error()
        permit_bound_download(self.proof())
        path=self.directory/'rpa_submit_receipt.json'
        record=json.loads(path.read_text());record['status']='click_pending'
        self.write(path.name,record)
        self.assertIsNone(self.proof())
        self.assertFalse(desktop.next_request(str(self.queue)))

    def test_frame_rebind_only_for_new_unique_prompt_with_gallery(self):
        self.seed_acknowledged_frame_error()
        proof=self.proof();permit_bound_download(proof)
        self.assertEqual(desktop.next_request(str(self.queue)),str(self.request_path))
        (self.directory/('rpa_response_'+self.request['execution_id']+'_download_control_failed.json')).write_bytes(
            (self.directory/'rpa_response.json').read_bytes())
        core={k:self.request[k] for k in ('identity','execution_id')}
        base={**core,'paid_requests':0,'handler_fingerprint':desktop.HANDLER_FINGERPRINT}
        name='rpa_dom_diagnostic_123.json'
        self.write('rpa_response.json',{**base,'status':'failed','recovery':'download_only',
            'error':desktop.IDENTITY_UNCONFIRMED+': 只读诊断='+str(self.directory/name)})
        match={'prompt_matches':True,'testids':['generated-image-gallery'],'turn_key':'persisted-original-turn'}
        for turns,count in (([match,match],2),([match],2),([{**match,'turn_key':'older-user'}],1),([match],1)):
            self.write(name,{**base,'turn_count':count,'turns':turns})
            check=self.proof()
            self.assertEqual(check['lookup_attempted'], turns!=[match] or count!=1)
        check=self.proof()
        self.assertEqual(check['reconnect_turn_key'],match['turn_key'])
        self.assertFalse(desktop.next_request(str(self.queue)))
        permit_bound_download(check)
        self.assertEqual(desktop.next_request(str(self.queue)),str(self.request_path))
        self.assertFalse(desktop.next_request(str(self.queue)))
        self.assertTrue(desktop.download_recovery(self.request_path,self.request))
        from app.integrations.shadowbot_runtime_repair import unresolved_business_tickets
        self.assertIsNone(unresolved_business_tickets(self.fixture.storage,allowed_system_presubmit=check))

    def test_unknown_submitted_timeout_without_early_image_receipt_has_lookup_only_proof(self):
        before = {p.name:p.read_bytes() for p in self.directory.iterdir() if p.is_file()}
        proof = self.proof()
        self.assertIsNotNone(proof)
        self.assertTrue(proof['late_bound_image_recovery'])
        self.assertTrue(proof['lookup_only'])
        self.assertFalse(proof['completed'])
        self.assertEqual(proof['prompt_turn_key'],'original-user-turn')
        self.assertEqual({p.name:p.read_bytes() for p in self.directory.iterdir() if p.is_file()}, before)

    def test_ack_claim_chat_prompt_source_and_ledger_tampering_refuse(self):
        original = {p:p.read_bytes() for p in [*self.directory.iterdir(), *self.queue.iterdir(), self.ledger] if p.is_file()}
        changes = [('rpa_submit_receipt.json','status','not-acknowledged'),
            ('rpa_submit_receipt.json','prompt_turn_key','older-user'),
            ('rpa_submit_receipt.json','conversation_url','https://chatgpt.com/c/foreign'),
            ('rpa_presubmit_checkpoint.json','instruction_count',1),
            ('rpa_ui_state.json','execution_id','b'*32)]
        for name, key, value in changes:
            path = self.directory/name
            record = json.loads(original[path]); record[key] = value; path.write_text(json.dumps(record))
            self.assertIsNone(self.proof(), (name,key))
            path.write_bytes(original[path])
        claim = json.loads(self.recovery_claim.read_text()); claim['identity']='foreign'
        self.recovery_claim.write_text(json.dumps(claim)); self.assertIsNone(self.proof())
        self.recovery_claim.write_bytes(original[self.recovery_claim])
        self.fixture.state['prompts'][0]['prompt']='foreign prompt'; self.assertIsNone(self.proof())
        self.fixture.state['prompts'][0]['prompt']=self.fixture.job['prompt']
        self.fixture.source.write_bytes(b'foreign source'); self.assertIsNone(self.proof())
        self.fixture.source.write_bytes(b'original-video')
        self.ledger.write_text(json.dumps({'authorization_id':'wrong','requests':[]})); self.assertIsNone(self.proof())

    def test_explicit_permit_claim_is_idempotent_and_original_failure_files_remain(self):
        proof = self.proof(); self.assertIsNotNone(proof)
        initial = self.recovery_claim.read_bytes()
        original_response = (self.directory/'rpa_response.json').read_bytes()
        self.assertFalse(desktop.next_request(str(self.queue)))
        permit_bound_download(proof)
        selected = desktop.next_request(str(self.queue))
        self.assertEqual(selected, str(self.request_path))
        self.assertFalse(desktop.next_request(str(self.queue)))
        self.assertEqual(self.recovery_claim.read_bytes(), initial)
        self.assertEqual((self.directory/'rpa_response.json').read_bytes(), original_response)

    def test_stripped_late_flag_cannot_downgrade_permit_or_claim(self):
        proof=self.proof();permit_bound_download(proof)
        path=self.directory/'one_click_download_repair.json'
        permit=json.loads(path.read_text());permit.pop('late_bound_image_recovery');path.write_text(json.dumps(permit))
        self.assertFalse(desktop.download_repair_permitted(self.directory,self.request,expected_action='resume_download_only'))
        self.assertFalse(desktop.next_request(str(self.queue)))
        self.assertFalse((self.queue/(self.request['execution_id']+'.download-recovery-'+desktop.HANDLER_FINGERPRINT+'.claim.json')).exists())

    def test_fresh_generation_download_does_not_require_an_existing_response(self):
        (self.directory/'rpa_response.json').unlink()
        (self.directory/'rpa_ui_state.json').unlink()
        # A normal new image reaches download before any response is persisted.
        evidence={'prompt_matches':True,'prompt_count':1,'count':1,'candidate_count':1,
            'prompt_turn_key':'fresh-user','turn_key':'fresh-assistant','src':'blob:fresh','viewer_open':False}
        page=SimpleNamespace(get_url=lambda:self.request['chatgpt_url'],
            execute_javascript=lambda script,**kwargs:json.dumps(evidence if script==desktop.BIND_IMAGE else {}))
        legacy=SimpleNamespace(control=Mock(),download_image=Mock(),check_conversation=Mock(),
            check_blocker=Mock(),save_response=Mock(),SNAPSHOT='unit-snapshot')
        export=Mock(return_value={'image':'unit-fresh-image','image_sha256':'unit-sha'})
        with patch.object(desktop,'legacy_consumer',return_value=legacy), \
             patch.object(desktop,'system_page_presubmit_recovery',return_value=False), \
             patch.object(desktop,'presubmit_recovery',return_value=False), \
             patch.object(desktop,'send_recovery',return_value=False), \
             patch.object(desktop,'download_recovery',return_value=False), \
             patch.object(desktop,'multiple_image_recovery_permitted',return_value=False), \
             patch.object(desktop,'download_to_job',export), \
             patch.object(desktop,'run_existing_conversation',side_effect=lambda worker,path,request:worker.download_image(page,request)):
            result=desktop.main({'request_path':str(self.request_path)})
        self.assertEqual(result['image'],'unit-fresh-image')
        export.assert_called_once()
        self.assertFalse((self.directory/'rpa_response.json').exists())

    def test_runtime_guard_allows_only_exact_late_download_ticket(self):
        from app.integrations.shadowbot_runtime_repair import unresolved_business_tickets
        proof = self.proof(); self.assertIsNotNone(proof)
        self.assertEqual(unresolved_business_tickets(self.fixture.storage, allowed_system_presubmit=proof),
                         'RPA_BUSINESS_REQUEST_UNCONFIRMED')
        permit_bound_download(proof)
        self.assertIsNone(unresolved_business_tickets(self.fixture.storage, allowed_system_presubmit=proof))
        changed = {**proof, 'prompt_turn_key':'foreign-turn'}
        self.assertEqual(unresolved_business_tickets(self.fixture.storage, allowed_system_presubmit=changed),
                         'RPA_BUSINESS_REQUEST_UNCONFIRMED')

    def complete(self):
        proof=self.proof();permit_bound_download(proof)
        self.assertEqual(desktop.next_request(str(self.queue)),str(self.request_path))
        image=self.directory/'chatgpt_background.png';image.write_bytes(b'unit-only-original-image')
        generated={**self.fixture.generated,'prompt_turn_key':'original-user-turn','turn_key':'original-assistant-turn',
            'candidate_count':1,'paid_requests':0}
        self.write('rpa_generated_image.json',generated)
        self.write('rpa_response.json',{**self.fixture.response,'status':'completed','recovery':'download_only','paid_requests':0,
            'handler_fingerprint':desktop.HANDLER_FINGERPRINT,'conversation_url':self.request['chatgpt_url'],
            'generated_turn_key':generated['turn_key'],'generated_src':generated['src'],
            'image':str(image),'image_sha256':hashlib.sha256(image.read_bytes()).hexdigest()})
        return image

    def test_completed_late_image_remains_proven_after_unknown_classification_and_rejects_tamper(self):
        image=self.complete()
        proof=self.proof();self.assertTrue(proof['completed'])
        self.fixture.run['error_code']='BACKGROUND_RESULT_VERIFIED_PENDING_CONTINUATION'
        self.assertEqual(self.proof()['image_sha256'],proof['image_sha256'])
        image.write_bytes(b'changed-image');self.assertIsNone(self.proof())
        image.write_bytes(b'unit-only-original-image')
        generated=json.loads((self.directory/'rpa_generated_image.json').read_text())
        generated['candidate_count']=2;self.write('rpa_generated_image.json',generated);self.assertIsNone(self.proof())
        generated['candidate_count']=1;self.write('rpa_generated_image.json',generated)
        claim_path=self.queue/(self.request['execution_id']+'.download-recovery-'+desktop.HANDLER_FINGERPRINT+'.claim.json')
        claim=json.loads(claim_path.read_text());claim['handler_fingerprint']='foreign';claim_path.write_text(json.dumps(claim))
        self.assertIsNone(self.proof())

    @unittest.skipUnless(shutil.which('node'),'Node required')
    def test_browser_reconnect_binds_one_new_turn_without_weakening_other_modes(self):
        script='''const bind=FUNCTION;
        const image={naturalWidth:1080,naturalHeight:1920,currentSrc:'blob:original',setAttribute(){}};
        const turn=(key,text)=>({textContent:text,getAttribute(){return key;},
          querySelectorAll(s){return s.endsWith(' img')?[image]:[{}];}});
        const original=turn('persisted','the full prompt Image generated');
        let turns=[turn('last-known','older image'),original];
        global.document={querySelectorAll(s){return s==='[data-turn-key]'?turns:[]}};
        const req={instruction:'the full prompt',expected_prompt_turn_key:'optimistic',
          ack_frame_reconnect:true,baseline_turn_keys:['last-known'],reconnect_turn_key:'persisted'};
        const run=r=>JSON.parse(bind(null,JSON.stringify(r)));
        const safe=run(req),generic=run({...req,ack_frame_reconnect:false}),old=run({...req,baseline_turn_keys:['persisted']});
        turns.push(turn('another','the full prompt'));const duplicate=run(req);
        process.stdout.write(JSON.stringify({safe,generic,old,duplicate}));'''.replace('FUNCTION',desktop.BIND_IMAGE)
        result=json.loads(subprocess.run([shutil.which('node'),'-e',script],capture_output=True,text=True,check=True).stdout)
        self.assertEqual(result['safe']['prompt_turn_key'],'persisted')
        self.assertEqual(result['safe']['rebound_from_prompt_turn_key'],'optimistic')
        for case in ('generic','old','duplicate'):
            self.assertFalse(result[case]['prompt_matches'])

    @unittest.skipUnless(shutil.which('node'),'Node required')
    def test_browser_binding_requires_original_ack_user_turn_and_one_assistant_image(self):
        script='''const bind=FUNCTION;
        const image=src=>({naturalWidth:1080,naturalHeight:1920,currentSrc:src,setAttribute(){},removeAttribute(){}});
        const user={textContent:'exact full original instruction',getAttribute(n){return n==='data-turn-key'?'ack-user':n==='data-message-author-role'?'user':null},querySelectorAll(){return []}};
        let images=[image('blob:original')];
        const assistant={textContent:'已生成图像1',getAttribute(n){return n==='data-turn-key'?'ack-assistant':n==='data-message-author-role'?'assistant':null},querySelectorAll(s){
          if(s==='[data-testid="generated-image-gallery"], [data-testid="generated-image-preview"]')return [{}];
          if(s==='[data-testid="generated-image-preview"] img, [data-testid="generated-image-gallery"] img')return images;
          return [];
        }};
        let turns=[user,assistant];global.document={querySelectorAll(s){return s==='[data-turn-key]'?turns:[]}};
        const request={instruction:'exact full original instruction',expected_prompt_turn_key:'ack-user'};
        const exact=JSON.parse(bind(null,JSON.stringify(request)));
        const foreign=JSON.parse(bind(null,JSON.stringify({...request,expected_prompt_turn_key:'foreign-user'})));
        images.push(image('blob:second'));const multiple=JSON.parse(bind(null,JSON.stringify(request)));
        turns.push(user);const duplicate=JSON.parse(bind(null,JSON.stringify(request)));
        process.stdout.write(JSON.stringify({exact,foreign,multiple,duplicate}));'''.replace('FUNCTION',desktop.BIND_IMAGE)
        result=json.loads(subprocess.run([shutil.which('node'),'-e',script],capture_output=True,text=True,check=True).stdout)
        self.assertEqual(result['exact']['prompt_turn_key'],'ack-user')
        self.assertEqual(result['exact']['turn_key'],'ack-assistant')
        self.assertEqual(result['exact']['src'],'blob:original')
        self.assertFalse(result['foreign']['prompt_matches'])
        self.assertEqual(result['multiple']['count'],2);self.assertIsNone(result['multiple']['src'])
        self.assertFalse(result['duplicate']['prompt_matches'])

    def test_standing_unlimited_authorization_proves_late_download_without_ledger(self):
        self.ledger.unlink()
        self.assertIsNone(self.proof())
        active_path = self.fixture.storage / 'external_budget/active.json'
        active_path.write_text(json.dumps({
            'id': 'auth-videofusion-standing-production',
            'status': 'APPROVED',
            'limit_policy': 'LIMITED',
            'limits': {'prompt': None, 'background': None},
        }))
        self.assertIsNone(self.proof())
        active_path.write_text(json.dumps({
            'id': 'auth-videofusion-standing-production',
            'status': 'APPROVED',
            'limit_policy': 'UNLIMITED_USER_AUTHORIZED',
            'limits': {'prompt': None, 'background': None},
        }))
        proof = self.proof()
        self.assertIsNotNone(proof)
        self.assertTrue(proof['late_bound_image_recovery'])
        self.assertEqual(proof['reservation_authorization_id'], 'auth-videofusion-standing-production')
        self.assertEqual(proof['reservation_ledger_sha256'], hashlib.sha256(active_path.read_bytes()).hexdigest())


class LateBoundOriginalBatchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from app.integrations.production_service import ProductionService
        from test_real_review import MemoryRepository
        self.fixture=LateBoundDownloadTests('runTest');self.fixture.setUp()
        f=self.fixture.fixture;self.task_id=f.task['id'];self.proof=self.fixture.proof()
        root=f.root;rgb=root/'RGB.mkv';rgb.write_bytes(b'unit-rgb')
        alpha=root/'Alpha.mkv';alpha.write_bytes(b'unit-alpha')
        manifest=root/'manifest.json';manifest.write_text('{"unit":"manifest"}')
        h=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
        source={**f.state['assets'][0],'id':'source-unit','storage_path':str(f.source),'legacy_reference':{}}
        person={'id':'person-unit','task_id':self.task_id,'type':'person','status':'approved','registry_status':'registered',
            'storage_path':str(rgb),'sha256':h(rgb),'legacy_reference':{'alpha_path':str(alpha),'alpha_sha256':h(alpha),
                'manifest_path':str(manifest),'manifest_sha256':h(manifest),'source_asset_id':source['id'],'source_sha256':source['sha256']}}
        item={'task_id':self.task_id,'person_asset_id':person['id'],'rgb_sha256':person['sha256'],
            'alpha_sha256':person['legacy_reference']['alpha_sha256'],'source_asset_id':source['id'],'source_sha256':source['sha256'],
            'ordinary_review_id':'review-20300101000000000000-approved'}
        task={**f.task,'execution_mode':'integration','status':'WAITING_MANUAL','current_stage':'background',
            'collector_result':{'decision':'accepted'},'context':{**f.task['context'],'production':{
                'batch_id':'original-batch','active_run_id':f.run['id'],'current_person_asset_id':person['id'],
                'waiting':{'stage':'background','reason':'UNKNOWN_EXTERNAL_REQUEST','prompt_id':'prompt-unit'}},
                'person_serial_queues':[{'id':'original-queue','status':'ACTIVE','cursor':0,'completed':[],
                    'items':[item],'last_error':{'code':'UNKNOWN_EXTERNAL_RESULT'}}]}}
        run={**f.run,'task_id':self.task_id,'status':'waiting_review','logs':[]}
        self.state={**f.state,'tasks':[task],'runs':[run],'assets':[source,person],
            'reviews':[{'id':item['ordinary_review_id'],'task_id':self.task_id,'asset_id':person['id'],'status':'approved'}],
            'audits':[{'task_id':self.task_id,'action':'review.approve','entity_id':item['ordinary_review_id']}],
            'batches':[{'id':'original-batch','status':'COMPLETED_WITH_ERRORS','task_ids':[self.task_id],
                'items':[{'task_id':self.task_id,'status':'WAITING_MANUAL','stage':'background'}]},
                {'id':'history-paused','status':'PAUSED','task_ids':['other-task'],'items':[]}],
            'settings':{'production_policy':{'auto_advance':True,'auto_resume':True}}}
        self.repository=MemoryRepository(self.state)
        self.repository.execution_disabled=lambda *args:False
        self.production=ProductionService.__new__(ProductionService)
        self.production.repository=self.repository;self.production.settings=f.settings
        self.production.start_lock=asyncio.Lock();self.production.jobs={}
        self.production.registry=SimpleNamespace(allowed_path=lambda p:Path(p),content=lambda aid:(Path(
            next(a['storage_path']for a in self.repository.state()['assets']if a['id']==aid)), 'video/mp4'))
        self.production._first_review_approved=lambda *args:True  # Fixture BG02; first-review gate is separately tested below.
        self.production._external_authorization=lambda *args:{'ready':True}
        self.production.launch=AsyncMock()
        self.production.continue_task=AsyncMock(side_effect=AssertionError('must retain original batch'))
        self.production.closing=False

    async def asyncTearDown(self):
        self.fixture.doCleanups()

    def binding(self,proof=None):
        s=self.repository.state()
        return self.production._late_bound_background_binding(s,s['tasks'][0],s['runs'][0],proof or self.proof)

    async def test_legacy_frame_failure_is_discoverable_before_unrelated_ai_diagnostics(self):
        self.fixture.seed_acknowledged_frame_error()
        self.repository.mutate(lambda s:s['runs'][0].update(status='failed',
            error_code='LEGACY_STAGE_FAILED', error_message=FRAME_ERROR))
        plan=self.production.repair_plan(self.task_id)
        self.assertEqual(plan['action'],'RECOVER_BOUND_BACKGROUND')
        self.assertEqual(plan['known_bug_id'],'BG-RPA-ACK-BROWSER-FRAME')
        self.assertEqual(plan['late_download_binding']['batch_id'],'original-batch')
        self.assertEqual(plan['paid_requests'],0)

    async def test_completed_watcher_classifies_exact_unknown_and_queues_original_batch_once(self):
        binding=self.binding();self.assertIsNotNone(binding)
        def intent(state):
            state['tasks'][0]['context']['production']['bound_download_recovery']={'status':'PENDING',
                'run_id':'run-unit','identity':self.proof['identity'],'execution_id':self.proof['execution_id'],
                'prompt_id':'prompt-unit','person_asset_id':'person-unit','late_download_binding':binding}
        self.repository.mutate(intent)
        self.fixture.complete()
        before=self.repository.state()
        await self.production._resume_completed_bound_downloads()
        after=self.repository.state()
        self.assertEqual(after['batches'][0]['id'],'original-batch')
        self.assertEqual(after['batches'][0]['status'],'QUEUED')
        self.assertEqual(after['batches'][1],before['batches'][1])
        self.assertEqual(len(after['batches']),len(before['batches']))
        self.assertEqual(after['runs'][0]['error_code'],'BACKGROUND_RESULT_VERIFIED_PENDING_CONTINUATION')
        history=after['tasks'][0]['context']['production']['verified_background_results']
        self.assertEqual(history[0]['original_error_code'],'UNKNOWN_EXTERNAL_REQUEST')
        self.assertNotIn('last_error',after['tasks'][0]['context']['person_serial_queues'][0])
        self.production.launch.assert_awaited_once_with('original-batch')
        await self.production._resume_completed_bound_downloads()
        self.production.launch.assert_awaited_once()
        self.production.continue_task.assert_not_awaited()
        # The synchronous click can finish after the watcher consumed the same
        # intent. It must report the identical batch as reused, without requeue.
        completed=self.fixture.proof()
        reused=await self.production._resume_late_bound_background(self.task_id,'run-unit',completed)
        self.assertTrue(reused['accepted']);self.assertTrue(reused['reused'])
        self.assertEqual(reused['batch_id'],'original-batch')
        self.assertEqual(self.repository.state()['batches'],after['batches'])

    async def test_own_pause_foreign_review_person_or_other_unknown_blocks_original_binding(self):
        baseline=self.repository.state()
        mutations=[lambda s:s['batches'][0].update(status='PAUSED'),
            lambda s:s['reviews'][0].update(status='pending'),
            lambda s:s['tasks'][0]['context']['production'].update(current_person_asset_id='foreign'),
            lambda s:s['runs'].append({'id':'other-unknown','task_id':self.task_id,'status':'failed',
                'error_code':'UNKNOWN_EXTERNAL_REQUEST','stage':'background'}),
            lambda s:s['batches'][0]['task_ids'].append('foreign')]
        for mutate in mutations:
            self.repository.value=copy.deepcopy(baseline);self.repository.mutate(mutate)
            self.assertIsNone(self.binding())
        self.repository.value=copy.deepcopy(baseline)
        self.production._first_review_approved=lambda *args:False
        self.assertIsNone(self.binding())

    async def test_other_unknown_file_ticket_blocks_before_intent_or_permit(self):
        proof=self.fixture.proof();binding=self.binding(proof)
        plan={'run_id':'run-unit','download_proof':proof,'late_download_binding':binding}
        with patch('app.integrations.production_service.unresolved_business_tickets',return_value='RPA_BUSINESS_REQUEST_UNCONFIRMED'), \
             patch('app.integrations.production_service.permit_bound_download') as permit:
            result=await self.production._recover_bound_background(self.task_id,plan)
        self.assertFalse(result['accepted']);permit.assert_not_called()
        self.assertNotIn('bound_download_recovery',self.repository.state()['tasks'][0]['context']['production'])

    async def test_classified_pending_download_repair_plan_rebuilds_original_binding(self):
        proof=self.fixture.proof();binding=self.binding(proof)
        self.fixture.complete()
        def classified(state):
            state['runs'][0]['error_code']='BACKGROUND_RESULT_VERIFIED_PENDING_CONTINUATION'
            state['tasks'][0]['context']['production']['bound_download_recovery']={'status':'PENDING',
                'run_id':'run-unit','identity':proof['identity'],'execution_id':proof['execution_id'],
                'prompt_id':'prompt-unit','person_asset_id':'person-unit','late_download_binding':binding}
        self.repository.mutate(classified)
        # Avoid unrelated old AI diagnostics in this isolated fixture.
        self.production._ai_cutout_repair_plan=lambda *args:None
        self.production._background_dependency_plan=lambda *args:None
        self.production._restore_approved_first_review=lambda *args:False
        plan=self.production._repair_plan(self.task_id)
        self.assertEqual(plan['action'],'RECOVER_BOUND_BACKGROUND')
        self.assertEqual(plan['late_download_binding'],binding)

    async def test_disabled_auto_resume_or_advance_preserves_completed_download_and_batch_wait(self):
        proof=self.fixture.proof();binding=self.binding(proof)
        def seed(state):
            state['tasks'][0]['context']['production']['bound_download_recovery']={'status':'PENDING',
                'run_id':'run-unit','identity':proof['identity'],'execution_id':proof['execution_id'],
                'prompt_id':'prompt-unit','person_asset_id':'person-unit','late_download_binding':binding}
            state['settings']['production_policy']['auto_resume']=False
        self.repository.mutate(seed);self.fixture.complete()
        before=self.repository.state()
        await self.production._resume_completed_bound_downloads()
        self.assertEqual(self.repository.state(),before)
        self.production.launch.assert_not_awaited()
        self.repository.mutate(lambda s:s['settings']['production_policy'].update(auto_advance=False))
        result=await self.production._resume_late_bound_background(self.task_id,'run-unit',self.fixture.proof())
        self.assertFalse(result['accepted']);self.assertEqual(result['error_code'],'AUTO_ADVANCE_DISABLED')
        self.assertEqual(self.repository.state()['batches'],before['batches'])

    async def test_automatic_videofusion_receipt_with_ready_person_binds_late_download(self):
        receipt_id = 'a' * 64
        def set_ready_without_receipt(state):
            state['assets'][1]['status'] = 'READY'
            item = state['tasks'][0]['context']['person_serial_queues'][0]['items'][0]
            item['ordinary_review_id'] = None
            item['manual_review_id'] = None
        self.repository.mutate(set_ready_without_receipt)
        self.assertIsNone(self.binding())
        def set_automatic_receipt(state):
            state['tasks'][0]['context']['production']['videofusion_policy'] = {
                'approval_version_id': receipt_id
            }
            item = state['tasks'][0]['context']['person_serial_queues'][0]['items'][0]
            item['automatic_videofusion_receipt_id'] = receipt_id
        self.repository.mutate(set_automatic_receipt)
        self.production._automatic_videofusion_receipt_valid = lambda *args, **kwargs: True
        binding = self.binding()
        self.assertIsNotNone(binding)
        self.assertEqual(binding['automatic_videofusion_receipt_id'], receipt_id)

