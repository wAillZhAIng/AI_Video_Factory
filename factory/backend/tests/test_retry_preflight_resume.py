"""Same claimed execution recovery with fake SDK; no business actions."""
import hashlib,json,sqlite3,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import test_approved_background_retry_handler as original
H=original.H
REAL_PERMISSION=H._approved_background_retry_permission
class PreflightResumeTests(unittest.TestCase):
 click=original.RetryHandlerTests.click
 js=original.RetryHandlerTests.js
 claim=original.RetryHandlerTests.claim
 unchanged=original.RetryHandlerTests.unchanged
 def setUp(self):
  original.RetryHandlerTests.setUp(self);self.claim();self.revoked=False
  self.original_files={p:p.read_bytes() for p in (self.path,self.permit,self.queue/(self.execution+'.claim.json'),self.rpa/'approved_background_retry_claims'/(self.once+'.claim.json'))}
  old={'schema':'factory.approved-background-retry-result.v1','status':'UNKNOWN','handler_sha256':'99601b7b0dde36bffa4bb6936ea980e26239957c1ecf9169a3a14c646de0b7db','error_code':'EXPLICIT_RETRY_PREFLIGHT_CHANGED','error':'OperationalError: database is locked','external_submission_count':0}
  self.failed=json.dumps(old,sort_keys=True).encode();self.failed_sha=hashlib.sha256(self.failed).hexdigest();self.archive=self.directory/('rpa_response_preflight_database_locked_'+self.failed_sha[:16]+'.json');self.archive.write_bytes(self.failed)
  self.proof={'key':'e'*64,'policy':H.PREFLIGHT_RESUME_POLICY,'failed_response_path':str(self.archive),'failed_response_sha256':self.failed_sha}
  self.resume_permit=self.directory/'preflight_resume_permit.json';self.resume_permit.write_text(json.dumps({'key':self.proof['key'],'binding':self.binding,'action':H.PREFLIGHT_RESUME_ACTION}))
  self.marker=self.rpa/'approved_background_retry_claims'/(self.once+'.preflight-resume.claim.json')
  def permission(path,*,include_resume=False,require_unsubmitted=False):
   if self.revoked:raise ValueError('approval withdrawn')
   if self.archive.read_bytes()!=self.failed:raise ValueError('archived failure hash changed')
   if not self.resume_permit.is_file():raise ValueError('resume permit missing')
   if require_unsubmitted:
    H._assert_preflight_unsubmitted(self.directory)
    if (self.directory/'rpa_response.json').exists():raise ValueError('response not archived')
   value=(self.path,self.request,self.binding)
   return (*value,self.proof) if include_resume else value
  p=patch.object(H,'_approved_background_retry_permission',side_effect=permission);p.start();self.addCleanup(p.stop)
 def select(self):return H._next_approved_background_retry(self.queue)
 def assert_original_unchanged(self):
  for path,data in self.original_files.items():self.assertEqual(path.read_bytes(),data)
  self.assertEqual(self.archive.read_bytes(),self.failed);self.unchanged()
 def test_same_execution_same_claim_resumes_once_and_emits_bound_resume_evidence(self):
  before=set(self.queue.iterdir());self.assertEqual(self.select(),str(self.path));value=H.run_approved_background_retry(self.path)
  self.assertEqual(value['status'],'READY',value.get('error'));self.assertEqual(value['execution_id'],self.execution);self.assertEqual(self.clicked,1)
  self.assertEqual(value['preflight_resume']['claim_sha256'],original.sha(self.marker));self.assertEqual(value['preflight_resume']['failed_response_sha256'],self.failed_sha)
  intent=json.loads((self.directory/'submission_once.json').read_text());self.assertEqual(intent['preflight_resume_key'],self.proof['key']);self.assertEqual(intent['preflight_resume_claim_sha256'],original.sha(self.marker))
  self.assertEqual(set(self.queue.iterdir()),before);self.assertIsNone(self.select());self.assertEqual(H.run_approved_background_retry(self.path),value);self.assertEqual(self.clicked,1);self.assert_original_unchanged()
 def test_claim_is_once_across_handler_fingerprint_changes(self):
  self.assertEqual(self.select(),str(self.path));before=self.marker.read_bytes()
  with patch.object(H,'HANDLER_FINGERPRINT','new-handler'):self.assertIsNone(self.select())
  self.assertEqual(self.marker.read_bytes(),before);self.assertEqual(self.clicked,0)
 def test_durable_intent_or_ack_or_image_blocks_before_new_resume_claim(self):
  for name in ('submission_once.json','rpa_submit_receipt.json','background.png'):
   with self.subTest(name=name):
    p=self.directory/name;p.write_bytes(b'existing')
    with self.assertRaises(ValueError):self.select()
    self.assertFalse(self.marker.exists());self.assertEqual(self.clicked,0);p.unlink()
 def test_unarchived_response_is_not_claimed(self):
  (self.directory/'rpa_response.json').write_bytes(self.failed);self.assertIsNone(self.select());self.assertFalse(self.marker.exists())
 def test_changed_failed_receipt_or_revoked_permission_does_not_claim_or_send(self):
  self.archive.write_bytes(b'changed')
  with self.assertRaisesRegex(ValueError,'hash changed'):self.select()
  self.assertFalse(self.marker.exists());self.archive.write_bytes(self.failed);self.revoked=True
  with self.assertRaisesRegex(ValueError,'withdrawn'):self.select()
  self.assertFalse(self.marker.exists());self.assertEqual(self.clicked,0)
 def test_send_unknown_keeps_same_claim_and_never_repeats(self):
  self.assertEqual(self.select(),str(self.path));self.fail_click=True;value=H.run_approved_background_retry(self.path)
  self.assertEqual(value['status'],'UNKNOWN');self.assertEqual(self.clicked,1);self.assertTrue((self.directory/'submission_once.json').exists());self.assertIsNone(self.select());self.assertEqual(H.run_approved_background_retry(self.path),value);self.assertEqual(self.clicked,1);self.assert_original_unchanged()
 def test_removed_resume_permit_cannot_downgrade_real_permission_to_original_sender(self):
  self.assertEqual(self.select(),str(self.path));self.resume_permit.unlink()
  resume={'status':'PENDING','key':self.proof['key']};record={'status':'PENDING_SUBMISSION','binding':self.binding,'preflight_resume':resume};task={'id':'task'}
  fake=SimpleNamespace(retry_identity=lambda b:self.identity,validate_retry_state=lambda *a,**kw:True,validate_retry_permission=lambda *a,**kw:True,validate_preflight_resume=lambda *a,**kw:(_ for _ in ()).throw(ValueError('resume permit missing')))
  with patch.object(H,'_approved_background_retry_permission',side_effect=REAL_PERMISSION),patch.object(H,'_explicit_retry_db_snapshots',return_value=[({},task,record)]),patch.object(H,'_explicit_retry_contract',return_value=fake):
   value=H.run_approved_background_retry(self.path)
  self.assertEqual(value['status'],'UNKNOWN');self.assertEqual(self.clicked,0);self.assertFalse((self.directory/'submission_once.json').exists())
class FullResumeContractTests(unittest.TestCase):
 setUp=original.RetryHandlerTests.setUp
 click=original.RetryHandlerTests.click
 js=original.RetryHandlerTests.js
 claim=original.RetryHandlerTests.claim
 unchanged=original.RetryHandlerTests.unchanged
 prepare_contract=original.FullResultContractTests.prepare_contract
 def prepare_preflight_contract(self):
  C=self.prepare_contract();self.claim();b=self.binding
  common={k:self.request[k] for k in ('action','identity','execution_id','once_key','consent_id','task_id','prompt_id','original_execution_id','instruction_sha256')}
  zero={'schema':'factory.approved-background-retry-result.v1','status':'UNKNOWN',**common,'conversation_url':self.request['chatgpt_url'],
   'handler_sha256':C.PREFLIGHT_FAILED_HANDLER,'error_code':'EXPLICIT_RETRY_PREFLIGHT_CHANGED','error':'OperationalError: database is locked',
   'external_submission_count':0,'billing_status':'UNCONFIRMED','capture_policy':'approved-background-retry-new-turn-v1'}
  base=self.queue/(self.execution+'.claim.json');once=self.rpa/'approved_background_retry_claims'/(b['once_key']+'.claim.json')
  paths={'request':self.path,'permit':self.permit,'claim':base,'once_claim':once}
  for name,path in paths.items():zero[name+'_path']=str(path);zero[name+'_sha256']=original.sha(path)
  response=self.directory/'rpa_response.json';response.write_text(json.dumps(zero));failed=response.read_bytes()
  proof=C._preflight_original_receipt(self.path,b,response);archive=Path(proof['failed_response_path']);response.rename(archive)
  permit=self.directory/'preflight_resume_permit.json'
  pem={'schema':'factory.approved-background-retry-preflight-resume.v1','action':C.PREFLIGHT_RESUME_ACTION,**proof,
    **{k:self.request[k] for k in ('identity','execution_id','once_key','consent_id','task_id','prompt_id')},'binding':b,
    'request_path':str(self.path),'original_permit_path':str(self.permit),
    'base_claim_path':str(base),'base_claim_sha256':original.sha(base),'once_claim_path':str(once),'once_claim_sha256':original.sha(once),
    'max_submissions':1,'no_new_reservation':True}
  permit.write_text(json.dumps(pem));resume={**proof,'status':'PENDING','permit_path':str(permit),'permit_sha256':original.sha(permit)}
  originals={p:p.read_bytes() for p in (*paths.values(),archive)}
  def permission(path,*,include_resume=False,require_unsubmitted=False):
   C.validate_retry_permission(path,self.permit,b)
   checked=C.validate_preflight_resume(path,b,expected_resume=resume,require_unsubmitted=require_unsubmitted)
   value=(self.path,self.request,b)
   return (*value,checked) if include_resume else value
  return C,resume,proof,permission,originals,archive,failed
 def test_real_shared_replay_accepts_same_claim_fake_sdk_resume_and_rejects_metadata_change(self):
  C,resume,proof,permission,originals,archive,failed=self.prepare_preflight_contract();b=self.binding
  with patch.object(H,'_approved_background_retry_permission',side_effect=permission):
   self.assertEqual(H._next_approved_background_retry(self.queue),str(self.path))
   out=H.run_approved_background_retry(self.path)
   self.assertEqual(out['status'],'READY',out.get('error'));self.assertEqual(self.clicked,1)
   verified=C.validate_retry_result(b,out,out['image']);self.assertEqual(verified['status'],'VALIDATED')
   altered=dict(out,preflight_resume=dict(out['preflight_resume'],failed_response_sha256='0'*64))
   with self.assertRaises(ValueError):C.validate_retry_result(b,altered,out['image'])
   self.assertIsNone(H._next_approved_background_retry(self.queue))
  for path,data in originals.items():self.assertEqual(path.read_bytes(),data)
  self.assertEqual(archive.read_bytes(),failed);self.assertEqual(self.clicked,1)
if __name__=='__main__':unittest.main()
