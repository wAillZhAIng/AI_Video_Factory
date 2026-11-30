"""No-send SDK image recovery, isolated files and fake SDK only."""
import ast,hashlib,json,unittest
from pathlib import Path
from unittest.mock import patch
import test_approved_background_retry_handler as base
H=base.H
class ImageRecoveryTests(unittest.TestCase):
 click=base.RetryHandlerTests.click
 js=base.RetryHandlerTests.js
 claim=base.RetryHandlerTests.claim
 unchanged=base.RetryHandlerTests.unchanged
 def setUp(self):
  base.RetryHandlerTests.setUp(self);self.claim();self.clicked=1;self.revoked=False
  self.baseline['matches']=[]
  directory=self.rpa/'approved_background_retry_claims';pre=directory/(self.once+'.preflight-resume.claim.json');guard=directory/(self.once+'.guard-resume.claim.json')
  pre.write_text('{"prior":"preflight"}');guard.write_text('{"prior":"guard"}')
  intent=self.directory/'submission_once.json';self.full_baseline={'url':self.request['chatgpt_url'],'turn_keys':['hotel','bath','other','quota','old-ack'],'matches':[],'duplicate_turn_keys':False}
  intent.write_text(json.dumps({'schema':'factory.approved-background-retry-submission.v1','baseline':self.full_baseline,'status':'CLICK_INTENT','max_submissions':1}))
  failed={'schema':'factory.approved-background-retry-result.v1','status':'UNKNOWN','action':'approved_background_retry',**{k:self.request[k] for k in ('identity','execution_id','once_key','consent_id','task_id','prompt_id')},'external_submission_count':1,'billing_status':'UNCONFIRMED','capture_policy':'approved-background-retry-new-turn-v1'}
  raw=json.dumps(failed).encode();archive=self.directory/('rpa_response_history_unconfirmed_'+hashlib.sha256(raw).hexdigest()[:16]+'.json');archive.write_bytes(raw)
  self.proof={'key':'e'*64,'policy':H.IMAGE_RECOVERY_POLICY,'failed_response_path':str(archive),'failed_response_sha256':base.sha(archive),'intent_sha256':base.sha(intent),'preflight_resume':{'claim_path':str(pre),'claim_sha256':base.sha(pre)},'guard_resume':{'claim_path':str(guard),'claim_sha256':base.sha(guard)}}
  self.image_permit=self.directory/'image_recovery_permit.json';self.image_permit.write_text(json.dumps({'action':H.IMAGE_RECOVERY_ACTION,'binding':self.binding,**self.proof}))
  self.image_claim=directory/(self.once+'.image-recovery.claim.json')
  original_base=self.queue/(self.execution+'.claim.json');once=directory/(self.once+'.claim.json')
  self.preserved={p:p.read_bytes() for p in (self.path,self.permit,original_base,once,pre,guard,intent,archive)}
  def permission(path,*,require_unrecovered=False):
   if self.revoked:raise ValueError('approval revoked')
   if require_unrecovered:
    if any((self.directory/n).exists() for n in ('rpa_image_recovery_ack.json','background.png','dom_evidence.json')):raise ValueError('already exported')
   return self.path,self.request,self.binding,self.proof
  for p in (patch.object(H,'_image_recovery_permission',side_effect=permission),patch.object(H,'_image_recovery_queue_safe',return_value=None)):
   p.start();self.addCleanup(p.stop)
 def select(self):return H._next_approved_background_retry(self.queue)
 def assert_preserved(self):
  for path,data in self.preserved.items():self.assertEqual(path.read_bytes(),data)
  self.unchanged()
 def test_main_routes_to_readonly_export_with_retained_tail_and_never_send_or_paste(self):
  self.draft=''
  self.assertEqual(self.select(),str(self.path));out=H.main({'request_path':str(self.path)})
  self.assertEqual(out['status'],'READY',out.get('error'));self.assertEqual(out['external_submission_count'],1);self.assertEqual(out['new_external_submissions'],0);self.assertEqual(out['paid_requests'],0)
  self.button.click.assert_not_called();self.legacy.control.assert_not_called();self.legacy.paste_instruction.assert_not_called()
  ack=json.loads(Path(out['submit_receipt_path']).read_text());self.assertEqual(ack['status'],'observed');self.assertEqual(ack['retained_baseline_suffix'],['old-ack']);self.assertEqual(ack['baseline_turn_keys'],self.full_baseline['turn_keys']);self.assertEqual(ack['new_ack_turn_key'],'new-ack')
  self.assertFalse((self.directory/'rpa_submit_receipt.json').exists());self.assertEqual(Path(out['image']).read_bytes(),self.png);self.assertIsNone(self.select());self.assert_preserved()
 def test_fingerprint_change_cannot_reclaim_readonly_action(self):
  self.assertEqual(self.select(),str(self.path));prior=self.image_claim.read_bytes()
  with patch.object(H,'HANDLER_FINGERPRINT','new-handler'):self.assertIsNone(self.select())
  self.assertEqual(self.image_claim.read_bytes(),prior);self.button.click.assert_not_called()
 def test_revoked_permission_after_claim_emits_unknown_with_image_metadata_without_sdk(self):
  self.assertEqual(self.select(),str(self.path));self.revoked=True;out=H.main({'request_path':str(self.path)})
  self.assertEqual(out['status'],'UNKNOWN');self.assertIsInstance(out['image_recovery'],dict);self.assertEqual(out['paid_requests'],0);self.web.get.assert_not_called();self.button.click.assert_not_called();self.assert_preserved()
 def test_missing_anchor_fails_without_send_and_preserves_intent(self):
  self.assertEqual(self.select(),str(self.path));original_js=self.page.execute_javascript.side_effect
  def js(script,**kwargs):
   if script==H.RETRY_HISTORY:return json.dumps({'url':self.request['chatgpt_url'],'turn_keys':['new-ack'],'matches':[{'turn_key':'new-ack','prompt_exact_count':1,'instruction_normalized':self.request['instruction']}],'duplicate_turn_keys':False})
   return original_js(script,**kwargs)
  self.page.execute_javascript.side_effect=js;out=H.main({'request_path':str(self.path)})
  self.assertEqual(out['status'],'UNKNOWN');self.button.click.assert_not_called();self.assertFalse((self.directory/'background.png').exists());self.assert_preserved()
 def test_completed_image_export_ignores_generation_quota_alert(self):
  self.alerts=['factory_model_usage_exhausted',"you've reached image generation limit"]
  self.assertEqual(self.select(),str(self.path));out=H.main({'request_path':str(self.path)})
  self.assertEqual(out['status'],'READY',out.get('error'));self.button.click.assert_not_called();self.legacy.control.assert_not_called()
 def test_readonly_login_remains_a_hold(self):
  self.alerts=['请登录'];self.assertEqual(self.select(),str(self.path));out=H.main({'request_path':str(self.path)})
  self.assertEqual(out['status'],'UNKNOWN');self.assertIn('login',out['error']);self.button.click.assert_not_called()
 def test_readonly_captcha_remains_a_hold(self):
  self.alerts=['CAPTCHA'];self.assertEqual(self.select(),str(self.path));out=H.main({'request_path':str(self.path)})
  self.assertEqual(out['status'],'UNKNOWN');self.assertIn('verification',out['error']);self.button.click.assert_not_called()
 def test_readonly_network_error_remains_a_hold(self):
  self.alerts=['网络错误'];self.assertEqual(self.select(),str(self.path));out=H.main({'request_path':str(self.path)})
  self.assertEqual(out['status'],'UNKNOWN');self.assertIn('page_error',out['error']);self.button.click.assert_not_called()
 def test_readonly_actor_has_no_click_control_paste_or_generation_calls(self):
  import inspect
  tree=ast.parse(inspect.getsource(H._execute_image_recovery))
  calls=[n.func.attr if isinstance(n.func,ast.Attribute) else n.func.id if isinstance(n.func,ast.Name) else '' for n in ast.walk(tree) if isinstance(n,ast.Call)]
  self.assertFalse({'click','control','paste_instruction','generate_background','run_approved_background_retry','navigate','reload'}&set(calls))
class FullImageRecoveryContractTests(unittest.TestCase):
 import test_retry_guard_continuation as guard_fixture
 setUp=guard_fixture.FullGuardContractTests.setUp
 click=guard_fixture.FullGuardContractTests.click
 js=guard_fixture.FullGuardContractTests.js
 claim=guard_fixture.FullGuardContractTests.claim
 unchanged=guard_fixture.FullGuardContractTests.unchanged
 prepare_contract=guard_fixture.FullGuardContractTests.prepare_contract
 prepare_preflight_contract=guard_fixture.FullGuardContractTests.prepare_preflight_contract
 prepare_guard_contract=guard_fixture.FullGuardContractTests.prepare_guard_contract
 def test_full_historical_intent_retained_suffix_download_only_and_real_result_replay(self):
  C,prior,guard,allowed,originals,first_archive,first_bytes,second_archive,second_bytes=self.prepare_guard_contract();b=self.binding
  self.baseline.update(turn_keys=['hotel','bath','other','quota','old-ack'],matches=[])
  with patch.object(H,'_approved_background_retry_permission',side_effect=allowed):
   self.assertEqual(H._next_approved_background_retry(self.queue),str(self.path))
   with patch.object(H,'_retry_new_ack',side_effect=ValueError('EXPLICIT_RETRY_HISTORY_UNCONFIRMED')):failure=H.run_approved_background_retry(self.path)
  self.assertEqual(failure['external_submission_count'],1);self.assertEqual(self.clicked,1)
  failure['handler_sha256']=C.IMAGE_RECOVERY_FAILED_HANDLER
  current=self.directory/'rpa_response.json';current.write_text(json.dumps(failure));failed_bytes=current.read_bytes();intent=self.directory/'submission_once.json'
  # Synthetic fixture seals only; production 69d/9bc constants never change.
  with patch.object(C,'IMAGE_RECOVERY_FAILED_RESPONSE_SHA',hashlib.sha256(failed_bytes).hexdigest()),patch.object(C,'IMAGE_RECOVERY_INTENT_SHA',base.sha(intent)):
   proof=C._sent_image_failure_receipt(b,current);archive=Path(proof['failed_response_path']);current.rename(archive)
   permit=self.directory/'image_recovery_permit.json'
   pem={'schema':'factory.approved-background-retry-image-recovery.v1','action':C.IMAGE_RECOVERY_ACTION,**proof,**{k:self.request[k] for k in ('identity','execution_id','once_key','consent_id','task_id','prompt_id')},'binding':b,'max_submissions':0,'paid_requests':0,'new_external_submissions':0,'download_only':True,'no_new_reservation':True}
   permit.write_text(json.dumps(pem));recovery={**proof,'status':'PENDING','permit_path':str(permit),'permit_sha256':base.sha(permit)}
   preserved={**originals,**{p:p.read_bytes() for p in (intent,archive,Path(guard['permit_path']),self.rpa/'approved_background_retry_claims'/(b['once_key']+'.guard-resume.claim.json'))}}
   def permission(path,*,require_unrecovered=False):
    C.validate_retry_permission(path,self.permit,b)
    checked=C.validate_image_recovery(path,b,expected_recovery=recovery,require_unrecovered=require_unrecovered)
    return self.path,self.request,b,checked
   self.button.click.reset_mock();self.legacy.control.reset_mock();self.legacy.paste_instruction.reset_mock();self.draft=''
   with patch.object(H,'_image_recovery_permission',side_effect=permission),patch.object(H,'_image_recovery_queue_safe',return_value=None):
    self.assertEqual(H._next_approved_background_retry(self.queue),str(self.path));result=H.main({'request_path':str(self.path)})
    self.assertEqual(result['status'],'READY',result.get('error'));self.button.click.assert_not_called();self.legacy.control.assert_not_called();self.legacy.paste_instruction.assert_not_called()
    verified=C.validate_retry_result(b,result,result['image']);self.assertEqual(verified['status'],'VALIDATED')
    bad=dict(result,image_recovery=dict(result['image_recovery'],intent_sha256='0'*64))
    with self.assertRaises(ValueError):C.validate_retry_result(b,bad,result['image'])
    self.assertIsNone(H._next_approved_background_retry(self.queue))
   for path,data in preserved.items():self.assertEqual(path.read_bytes(),data)
   self.assertEqual(archive.read_bytes(),failed_bytes);self.assertFalse((self.directory/'rpa_submit_receipt.json').exists())
   self.image_result=result;self.image_binding=b;self.image_contract=C
if __name__=='__main__':unittest.main()
