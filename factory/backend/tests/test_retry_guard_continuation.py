"""Same execution guard continuation; isolated files and fake SDK only."""
import hashlib,json,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import test_retry_preflight_resume as preflight
H=preflight.H
class GuardContinuationTests(unittest.TestCase):
 click=preflight.PreflightResumeTests.click
 js=preflight.PreflightResumeTests.js
 claim=preflight.PreflightResumeTests.claim
 unchanged=preflight.PreflightResumeTests.unchanged
 def setUp(self):
  preflight.PreflightResumeTests.setUp(self)
  self.assertEqual(preflight.PreflightResumeTests.select(self),str(self.path))
  prior=H._read_preflight_resume_claim(self.path,self.request,self.proof);self.prior_marker=self.marker
  second={'schema':'factory.approved-background-retry-result.v1','status':'UNKNOWN','error_code':'EXPLICIT_RETRY_RESULT_UNCONFIRMED','error':'ValueError: RPA_BUSINESS_REQUEST_UNCONFIRMED','external_submission_count':0,'handler_sha256':'b6990f201be04640fdf5a1fe3ca684aaeb6fdd50b216fa0d54aafd29b0d89a22','preflight_resume':prior}
  self.second=json.dumps(second,sort_keys=True).encode();self.second_sha=hashlib.sha256(self.second).hexdigest();self.second_archive=self.directory/('rpa_response_guard_unconfirmed_'+self.second_sha[:16]+'.json');self.second_archive.write_bytes(self.second)
  self.guard_proof={'key':'f'*64,'policy':H.GUARD_RESUME_POLICY,'failed_response_path':str(self.second_archive),'failed_response_sha256':self.second_sha,
   'prior_resume_key':prior['key'],'prior_permit_path':prior['permit_path'],'prior_permit_sha256':prior['permit_sha256'],'prior_claim_path':prior['claim_path'],'prior_claim_sha256':prior['claim_sha256'],'prior_failed_response_path':prior['failed_response_path'],'prior_failed_response_sha256':prior['failed_response_sha256']}
  self.guard_permit=self.directory/'guard_resume_permit.json';self.guard_permit.write_text(json.dumps({'action':H.GUARD_RESUME_ACTION,'binding':self.binding,**self.guard_proof}))
  self.guard_marker=self.marker.with_name(self.once+'.guard-resume.claim.json')
  self.preserved={p:p.read_bytes() for p in (*self.original_files,self.resume_permit,self.prior_marker,self.archive,self.second_archive)}
  def permission(path,*,include_resume=False,include_guard=False,require_unsubmitted=False):
   if self.revoked:raise ValueError('approval withdrawn')
   if self.second_archive.read_bytes()!=self.second:raise ValueError('guard failure changed')
   if not self.guard_permit.is_file():raise ValueError('guard permit missing')
   if require_unsubmitted:
    H._assert_preflight_unsubmitted(self.directory)
    if (self.directory/'rpa_response.json').exists():raise ValueError('response not archived')
   basic=(self.path,self.request,self.binding)
   return (*basic,self.guard_proof if include_guard else self.proof) if include_guard or include_resume else basic
  p=patch.object(H,'_approved_background_retry_permission',side_effect=permission);p.start();self.addCleanup(p.stop)
 def select(self):return H._next_approved_background_retry(self.queue)
 def assert_preserved(self):
  for p,data in self.preserved.items():self.assertEqual(p.read_bytes(),data)
  self.unchanged()
 def test_guard_resumes_same_execution_preserves_three_claims_and_sends_only_once(self):
  before=set(self.queue.iterdir());self.assertEqual(self.select(),str(self.path));result=H.run_approved_background_retry(self.path)
  self.assertEqual(result['status'],'READY',result.get('error'));self.assertEqual(self.clicked,1);self.assertEqual(result['execution_id'],self.execution)
  self.assertEqual(result['guard_resume']['claim_path'],str(self.guard_marker));self.assertEqual(result['preflight_resume']['claim_path'],str(self.prior_marker))
  intent=json.loads((self.directory/'submission_once.json').read_text());self.assertEqual(intent['guard_resume_key'],self.guard_proof['key']);self.assertEqual(intent['guard_resume_claim_sha256'],hashlib.sha256(self.guard_marker.read_bytes()).hexdigest());self.assertEqual(intent['preflight_resume_key'],self.proof['key'])
  self.assertEqual(set(self.queue.iterdir()),before);self.assertIsNone(self.select());self.assertEqual(H.run_approved_background_retry(self.path),result);self.assertEqual(self.clicked,1);self.assert_preserved()
 def test_guard_claim_cannot_rearm_with_new_handler_fingerprint(self):
  self.assertEqual(self.select(),str(self.path));data=self.guard_marker.read_bytes()
  with patch.object(H,'HANDLER_FINGERPRINT','future-handler'):self.assertIsNone(self.select())
  self.assertEqual(self.guard_marker.read_bytes(),data);self.assertEqual(self.clicked,0)
 def test_intent_ack_image_or_changed_failure_does_not_claim_guard(self):
  for name in ('submission_once.json','rpa_submit_receipt.json','background.png'):
   p=self.directory/name;p.write_bytes(b'unknown')
   with self.assertRaises(ValueError):self.select()
   self.assertFalse(self.guard_marker.exists());p.unlink()
  self.second_archive.write_bytes(b'changed')
  with self.assertRaisesRegex(ValueError,'failure changed'):self.select()
  self.assertFalse(self.guard_marker.exists());self.assertEqual(self.clicked,0)
 def test_current_zero_response_must_be_archived_before_guard_claim(self):
  (self.directory/'rpa_response.json').write_bytes(self.second);self.assertIsNone(self.select());self.assertFalse(self.guard_marker.exists())
 def test_failed_send_keeps_guard_claim_and_never_repeats(self):
  self.assertEqual(self.select(),str(self.path));self.fail_click=True;out=H.run_approved_background_retry(self.path)
  self.assertEqual(out['status'],'UNKNOWN');self.assertEqual(self.clicked,1);self.assertTrue((self.directory/'submission_once.json').exists());self.assertIsNone(self.select());self.assertEqual(H.run_approved_background_retry(self.path),out);self.assertEqual(self.clicked,1);self.assert_preserved()
 def test_removed_guard_permit_cannot_downgrade_real_permission(self):
  self.assertEqual(self.select(),str(self.path));self.guard_permit.unlink()
  rec={'status':'PENDING_SUBMISSION','binding':self.binding,'preflight_resume':{'status':'PENDING'},'guard_resume':{'status':'PENDING'}}
  fake=SimpleNamespace(retry_identity=lambda b:self.identity,validate_retry_state=lambda *a,**k:True,validate_retry_permission=lambda *a,**k:True,validate_preflight_resume=lambda *a,**k:self.proof,validate_guard_resume=lambda *a,**k:(_ for _ in ()).throw(ValueError('guard missing')))
  with patch.object(H,'_approved_background_retry_permission',side_effect=preflight.REAL_PERMISSION),patch.object(H,'_explicit_retry_db_snapshots',return_value=[({}, {'id':'task'},rec)]),patch.object(H,'_explicit_retry_contract',return_value=fake):out=H.run_approved_background_retry(self.path)
  self.assertEqual(out['status'],'UNKNOWN');self.assertEqual(self.clicked,0);self.assertFalse((self.directory/'submission_once.json').exists())
class FullGuardContractTests(unittest.TestCase):
 setUp=preflight.FullResumeContractTests.setUp
 click=preflight.FullResumeContractTests.click
 js=preflight.FullResumeContractTests.js
 claim=preflight.FullResumeContractTests.claim
 unchanged=preflight.FullResumeContractTests.unchanged
 prepare_contract=preflight.FullResumeContractTests.prepare_contract
 prepare_preflight_contract=preflight.FullResumeContractTests.prepare_preflight_contract
 def prepare_guard_contract(self):
  C,prior,first,permission,originals,archive,failed=self.prepare_preflight_contract();b=self.binding
  with patch.object(H,'_approved_background_retry_permission',side_effect=permission):self.assertEqual(H._next_approved_background_retry(self.queue),str(self.path))
  previous=H._read_preflight_resume_claim(self.path,self.request,first)
  second=json.loads(archive.read_text());second.update(handler_sha256=C.GUARD_FAILED_HANDLER,error_code='EXPLICIT_RETRY_RESULT_UNCONFIRMED',error='ValueError: RPA_BUSINESS_REQUEST_UNCONFIRMED',preflight_resume=previous)
  current=self.directory/'rpa_response.json';current.write_text(json.dumps(second));second_bytes=current.read_bytes()
  # This is a synthetic local fixture; only its explicit SHA seal differs from
  # the immutable production 7a receipt. All other protocol validators are real.
  seal=patch.object(C,'GUARD_FAILED_RESPONSE_SHA',hashlib.sha256(second_bytes).hexdigest());seal.start();self.addCleanup(seal.stop)
  proof=C._guard_failure_receipt(b,prior,current);second_archive=Path(proof['failed_response_path']);current.rename(second_archive)
  pem={'schema':'factory.approved-background-retry-guard-resume.v1','action':C.GUARD_RESUME_ACTION,**proof,
   **{k:self.request[k] for k in ('identity','execution_id','once_key','consent_id','task_id','prompt_id')},'binding':b,'max_submissions':1,'no_new_reservation':True}
  permit=self.directory/'guard_resume_permit.json';permit.write_text(json.dumps(pem));guard={**proof,'status':'PENDING','permit_path':str(permit),'permit_sha256':hashlib.sha256(permit.read_bytes()).hexdigest()}
  originals.update({p:p.read_bytes() for p in (Path(previous['claim_path']),Path(previous['permit_path']),second_archive)})
  def allowed(path,*,include_resume=False,include_guard=False,require_unsubmitted=False):
   C.validate_retry_permission(path,self.permit,b)
   a=C.validate_preflight_resume(path,b,expected_resume=prior,require_unsubmitted=require_unsubmitted)
   g=C.validate_guard_resume(path,b,expected_guard=guard,require_unsubmitted=require_unsubmitted)
   basic=(self.path,self.request,b)
   return (*basic,g if include_guard else a) if include_guard or include_resume else basic
  return C,prior,guard,allowed,originals,archive,failed,second_archive,second_bytes
 def test_real_file_contract_accepts_guard_result_with_both_prior_chains(self):
  C,prior,guard,allowed,originals,archive,failed,second_archive,second_bytes=self.prepare_guard_contract();b=self.binding
  with patch.object(H,'_approved_background_retry_permission',side_effect=allowed):
   self.assertEqual(H._next_approved_background_retry(self.queue),str(self.path));result=H.run_approved_background_retry(self.path)
   self.assertEqual(result['status'],'READY',result.get('error'));self.assertEqual(self.clicked,1)
   verified=C.validate_retry_result(b,result,result['image']);self.assertEqual(verified['status'],'VALIDATED')
   bad=dict(result,guard_resume=dict(result['guard_resume'],failed_response_sha256='0'*64))
   with self.assertRaises(ValueError):C.validate_retry_result(b,bad,result['image'])
   self.assertIsNone(H._next_approved_background_retry(self.queue))
  for path,data in originals.items():self.assertEqual(path.read_bytes(),data)
  self.assertEqual(archive.read_bytes(),failed);self.assertEqual(second_archive.read_bytes(),second_bytes);self.assertEqual(self.clicked,1)
if __name__=='__main__':unittest.main()
