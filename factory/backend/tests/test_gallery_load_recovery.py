"""Only isolated fake pages/files: no real browser, SDK or provider is invoked."""
import copy
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest

NODE = shutil.which('node') or '/Users/xiaoyao/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node'
from unittest.mock import Mock, patch

from app.integrations import factory_shadowbot_chatgpt as desktop


class GalleryLoadRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temporary=tempfile.TemporaryDirectory();self.addCleanup(self.temporary.cleanup)
        self.directory=Path(self.temporary.name)
        self.path=self.directory/'background_image_request.json'
        self.request={'action':'generate','identity':'a'*64,'execution_id':'b'*32,
            'chatgpt_url':'https://chatgpt.com/c/12345678-1234-1234-1234-123456789abc','instruction':'exact original prompt'}
        self.path.write_text(json.dumps(self.request))
        self.late={k:'bound-'+k for k in desktop.LATE_DOWNLOAD_PROOF_KEYS}
        self.late.update(identity=self.request['identity'],execution_id=self.request['execution_id'],
            prompt_turn_key='original-ack',request_path=str(self.path),baseline_turn_keys=['previous'],
            request_sha256=hashlib.sha256(self.path.read_bytes()).hexdigest())
        self.empty={'prompt_matches':True,'prompt_count':1,'count':0,'candidate_count':0,
            'gallery_count':1,'image_node_count':0,'load_state':'GALLERY_PLACEHOLDER',
            'prompt_turn_key':'original-ack','turn_key':'original-ack','viewer_open':False,'src':None}
        self.ready={**self.empty,'count':1,'candidate_count':1,'image_node_count':1,'load_state':'READY','src':'blob:original'}
        self.snapshot={'url':self.request['chatgpt_url'],'editors':[{'tag':'DIV','id':'','role':'textbox',
            'editable':'true','label':'询问 ChatGPT','disabled':False,'input_text':''}],'buttons':[]}
        self.after=copy.deepcopy(self.ready)
        self.navigations=[];self.page=SimpleNamespace(get_url=lambda:self.request['chatgpt_url'],
            execute_javascript=self.execute,navigate=self.navigate)
        self.legacy=SimpleNamespace(SNAPSHOT='FAKE_SNAPSHOT',fixed_chat_url=lambda x:x.rstrip('/'),
            check_conversation=Mock(),check_blocker=Mock())
        self.real_late_proof=desktop.late_submitted_download_proof
        self.real_permit=desktop.download_repair_permitted
        self.proof_patch=patch.object(desktop,'late_submitted_download_proof',return_value=copy.deepcopy(self.late))
        self.permit_patch=patch.object(desktop,'download_repair_permitted',return_value=True)
        self.alert_patch=patch.object(desktop,'_visible_alerts',return_value=[])
        self.proof_mock=self.proof_patch.start();self.addCleanup(self.proof_patch.stop)
        self.permit_mock=self.permit_patch.start();self.addCleanup(self.permit_patch.stop)
        self.alert_mock=self.alert_patch.start();self.addCleanup(self.alert_patch.stop)

    def execute(self,script,**kwargs):
        if script==self.legacy.SNAPSHOT:return json.dumps(self.snapshot)
        if script==desktop.BIND_IMAGE:
            request=json.loads(kwargs['argument'])
            self.assertEqual(request['expected_prompt_turn_key'],'original-ack')
            self.assertEqual(request['instruction'],'exact original prompt')
            return json.dumps(self.after if self.navigations else self.empty)
        raise AssertionError('Unexpected page operation')

    def navigate(self,url,**kwargs):
        marker=json.loads((self.directory/'gallery_load_recovery_once.json').read_text())
        self.assertEqual(marker['status'],'NAVIGATION_INTENT_CONSUMED')
        self.assertEqual(marker['max_navigations'],1)
        self.assertEqual(marker['paid_requests'],0)
        self.assertEqual(marker['new_external_submissions'],0)
        self.assertEqual(marker['prompt_turn_key'],'original-ack')
        self.assertEqual(marker['request_sha256'],self.late['request_sha256'])
        self.assertEqual(url,self.request['chatgpt_url']);self.assertEqual(kwargs,{'load_timeout':0})
        self.navigations.append(url)

    def recover(self,**kwargs):
        return desktop._recover_late_gallery_load(self.page,self.legacy,self.path,self.request,self.empty,self.late,**kwargs)

    def test_exact_placeholder_recovers_after_one_same_url_readonly_navigation(self):
        result=self.recover(wait_seconds=0)
        self.assertEqual(result,self.ready);self.assertEqual(len(self.navigations),1)
        self.assertGreaterEqual(self.proof_mock.call_count,4)
        for call in self.permit_mock.call_args_list:
            self.assertEqual(call.kwargs,{'expected_action':'resume_download_only'})
        outcomes=list(self.directory.glob('gallery_load_recovery_outcome_*.json'))
        self.assertEqual(len(outcomes),1);self.assertEqual(json.loads(outcomes[0].read_text())['status'],'READY')
        # There are no controls, paste, click or send methods on this fake page.
        self.assertEqual(set(vars(self.page)),{'get_url','execute_javascript','navigate'})

    def test_foreign_ack_multiple_images_unknown_gallery_and_viewer_never_reload(self):
        cases=[{'prompt_turn_key':'foreign'},{'turn_key':'previous'},{'prompt_count':2},
            {'count':2,'candidate_count':2},{'gallery_count':2},{'image_node_count':2},
            {'load_state':'UNCONFIRMED'},{'viewer_open':True},{'prompt_matches':False}]
        for changes in cases:
            with self.subTest(changes=changes):
                evidence={**self.empty,**changes}
                self.assertEqual(desktop._recover_late_gallery_load(self.page,self.legacy,self.path,self.request,evidence,self.late),evidence)
                self.assertFalse(self.navigations);self.assertFalse((self.directory/'gallery_load_recovery_once.json').exists())

    def test_missing_late_ack_never_reloads(self):
        result=desktop._recover_late_gallery_load(self.page,self.legacy,self.path,self.request,self.empty,None)
        self.assertEqual(result,self.empty);self.assertFalse(self.navigations)

    def test_missing_permit_or_changed_original_proof_never_consumes_navigation(self):
        for missing in ('permit','proof'):
            with self.subTest(missing=missing):
                self.permit_mock.return_value=missing!='permit'
                self.proof_mock.return_value=None if missing=='proof' else copy.deepcopy(self.late)
                with self.assertRaisesRegex(RuntimeError,desktop.IDENTITY_UNCONFIRMED):self.recover()
                self.assertFalse(self.navigations);self.assertFalse((self.directory/'gallery_load_recovery_once.json').exists())

    def test_changed_proof_hash_is_refused(self):
        self.proof_mock.return_value={**self.late,'submit_receipt_sha256':'foreign'}
        with self.assertRaisesRegex(RuntimeError,desktop.IDENTITY_UNCONFIRMED):self.recover()
        self.assertFalse(self.navigations)

    def test_existing_draft_and_active_generation_are_preserved(self):
        for changed in ('draft','active','active_aria'):
            with self.subTest(changed=changed):
                self.snapshot['editors'][0]['input_text']='human draft' if changed=='draft' else ''
                self.snapshot['buttons']=[{'text':'Stop generating'}] if changed=='active' else [{'label':'停止流式传输'}] if changed=='active_aria' else []
                with self.assertRaisesRegex(RuntimeError,desktop.GALLERY_LOAD_PENDING):self.recover()
                self.assertFalse((self.directory/'gallery_load_recovery_once.json').exists())
                self.assertFalse(self.navigations)

    def test_login_human_verification_and_usage_alerts_are_not_bypassed(self):
        for alert in ('captcha','登录','factory_model_usage_exhausted'):
            with self.subTest(alert=alert):
                self.alert_mock.return_value=[alert]
                with self.assertRaises(RuntimeError):self.recover()
                self.assertFalse(self.navigations);self.assertFalse((self.directory/'gallery_load_recovery_once.json').exists())

    def test_network_load_alert_may_reload_original_result(self):
        self.alert_mock.return_value=['failed to load']
        # A persistent alert after the GET is a real hold, never a send.
        with self.assertRaisesRegex(RuntimeError,'chatgpt_page_error:'):self.recover(wait_seconds=0)
        self.assertEqual(len(self.navigations),1)

    def test_durable_marker_prevents_reload_on_repeat_and_handler_upgrade(self):
        self.after=copy.deepcopy(self.empty)
        with self.assertRaisesRegex(RuntimeError,desktop.GALLERY_LOAD_PENDING):self.recover(wait_seconds=0)
        marker=(self.directory/'gallery_load_recovery_once.json').read_bytes()
        with patch.object(desktop,'HANDLER_FINGERPRINT','future-handler'):
            with self.assertRaisesRegex(RuntimeError,desktop.GALLERY_LOAD_PENDING):self.recover(wait_seconds=0)
        self.assertEqual(len(self.navigations),1)
        self.assertEqual((self.directory/'gallery_load_recovery_once.json').read_bytes(),marker)

    def test_navigation_failure_is_consumed_and_audited_before_retry(self):
        def fail(*args,**kwargs):
            self.navigate(*args,**kwargs);raise RuntimeError('known network failure')
        self.page.navigate=fail
        with self.assertRaisesRegex(RuntimeError,'known network failure'):self.recover(wait_seconds=0)
        outcome=json.loads(next(self.directory.glob('gallery_load_recovery_outcome_*.json')).read_text())
        self.assertTrue(outcome['navigation_attempted']);self.assertEqual(outcome['status'],'UNCONFIRMED')
        self.after=copy.deepcopy(self.empty)
        with self.assertRaisesRegex(RuntimeError,desktop.GALLERY_LOAD_PENDING):self.recover(wait_seconds=0)
        self.assertEqual(len(self.navigations),1)

    def test_postreload_duplicate_or_old_image_is_not_exported(self):
        for changed in ({'prompt_count':2},{'count':2,'candidate_count':2},{'turn_key':'previous'},
                {'prompt_turn_key':'foreign'}):
            with self.subTest(changed=changed):
                (self.directory/'gallery_load_recovery_once.json').unlink(missing_ok=True)
                self.navigations.clear();self.after={**self.ready,**changed}
                with self.assertRaisesRegex(RuntimeError,desktop.IDENTITY_UNCONFIRMED):self.recover(wait_seconds=0)
                self.assertEqual(len(self.navigations),1)

    def test_fixed_url_change_never_navigates(self):
        self.page.get_url=lambda:'https://chatgpt.com/c/foreign'
        with self.assertRaisesRegex(RuntimeError,desktop.IDENTITY_UNCONFIRMED):self.recover()
        self.assertFalse(self.navigations)

    def test_pending_wait_is_bounded_and_does_not_reload_again(self):
        self.after=copy.deepcopy(self.empty)
        clock=[0.0]
        def sleep(seconds):clock[0]+=seconds
        with patch.object(desktop.time,'monotonic',side_effect=lambda:clock[0]), patch.object(desktop.time,'sleep',side_effect=sleep):
            with self.assertRaisesRegex(RuntimeError,desktop.GALLERY_LOAD_PENDING):self.recover(wait_seconds=3)
        self.assertEqual(clock[0],3);self.assertEqual(len(self.navigations),1)

    def test_existing_consumed_marker_does_not_block_a_later_real_image(self):
        (self.directory/'gallery_load_recovery_once.json').write_text('{"historical":"consumed"}')
        self.navigations.append('historical-navigation')
        result=self.recover(wait_seconds=0)
        self.assertEqual(result,self.ready);self.assertEqual(len(self.navigations),1)

    def test_gallery_pending_keeps_original_late_proof_and_single_download_claim(self):
        from test_late_bound_download import LateBoundDownloadTests
        from app.integrations.background_download_repair import permit_bound_download
        fixture=LateBoundDownloadTests('runTest');fixture.setUp();self.addCleanup(fixture.doCleanups)
        request=fixture.request;directory=fixture.directory
        response=json.loads((directory/'rpa_response.json').read_text())
        response['error']=desktop.GALLERY_LOAD_PENDING+': original gallery pending'
        fixture.write('rpa_response.json',response)
        initial={p.name:p.read_bytes() for p in directory.iterdir() if p.is_file()}
        # The helper-only mocks must not replace the actual fixture proof here.
        with patch.object(desktop,'late_submitted_download_proof',self.real_late_proof), \
             patch.object(desktop,'download_repair_permitted',self.real_permit):
            proof=fixture.proof();self.assertIsNotNone(proof)
            self.assertTrue(proof['lookup_only']);self.assertEqual(proof['paid_requests'] if 'paid_requests' in proof else 0,0)
            permit_bound_download(proof)
            self.assertEqual(desktop.next_request(str(fixture.queue)),str(fixture.request_path))
            self.assertFalse(desktop.next_request(str(fixture.queue)))
        for name,data in initial.items():self.assertEqual((directory/name).read_bytes(),data)
        claims=list(fixture.queue.glob(request['execution_id']+'.download-recovery-'+desktop.HANDLER_FINGERPRINT+'.claim.json'))
        self.assertEqual(len(claims),1)
        claim=json.loads(claims[0].read_text());self.assertEqual(claim['action'],'resume_download_only');self.assertEqual(claim['paid_requests'],0)

    @unittest.skipUnless(Path(NODE).is_file(),'Node required')
    def test_dom_binding_diagnoses_exact_placeholder_without_selecting_history(self):
        script='''const bind=FUNCTION;
        const root={scrollIntoView(){}};let images=[];
        const turn={textContent:'exact original prompt',getAttribute(n){return n==='data-turn-key'?'ack':null},querySelectorAll(s){
          if(s==='[data-testid="generated-image-gallery"], [data-testid="generated-image-preview"]')return [root];
          if(s==='[data-testid="generated-image-preview"] img, [data-testid="generated-image-gallery"] img')return images;return []}};
        global.document={querySelectorAll(s){return s==='[data-turn-key]'?[turn]:[]}};
        const r={instruction:'exact original prompt',expected_prompt_turn_key:'ack'};
        const empty=JSON.parse(bind(null,JSON.stringify(r)));
        images=[{naturalWidth:0,naturalHeight:0,currentSrc:'blob:pending'}];
        const loading=JSON.parse(bind(null,JSON.stringify(r)));
        images=[{naturalWidth:941,naturalHeight:1672,currentSrc:'blob:original',setAttribute(){}}];
        const ready=JSON.parse(bind(null,JSON.stringify(r)));
        process.stdout.write(JSON.stringify({empty,loading,ready}));'''.replace('FUNCTION',desktop.BIND_IMAGE)
        result=json.loads(subprocess.run([NODE,'-e',script],capture_output=True,text=True,check=True).stdout)
        self.assertEqual(result['empty']['load_state'],'GALLERY_PLACEHOLDER')
        self.assertEqual(result['empty']['image_node_count'],0);self.assertIsNone(result['empty']['src'])
        self.assertEqual(result['loading']['load_state'],'IMAGE_LOADING')
        self.assertEqual(result['ready']['load_state'],'READY')
        self.assertEqual(result['ready']['src'],'blob:original')


if __name__=='__main__':unittest.main()
