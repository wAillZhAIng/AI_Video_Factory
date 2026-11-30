"""Isolated dual zero-send evidence, no real provider calls."""
import hashlib,importlib.util,json,os,unittest
from pathlib import Path
from unittest.mock import patch
from test_preflight_resume_proof import PreflightProofTests
import test_bg10_service_joint as joint
P=Path(__file__).resolve().parents[1]/'app/integrations/explicit_background_retry.py'
s=importlib.util.spec_from_file_location('guard_contract_under_test',P);C=importlib.util.module_from_spec(s);s.loader.exec_module(C)
class GuardProofTests(unittest.TestCase):
 def setUp(self):
  cpatch=patch('test_preflight_resume_proof.C',C);cpatch.start();self.addCleanup(cpatch.stop)
  self.old=PreflightProofTests('runTest');self.old.setUp();self.addCleanup(self.old.doCleanups)
  x=self.old;self.state=x.state;self.task=x.task;self.b=x.b;self.d=x.d;self.root=x.j.root
  first=C.preflight_failure_evidence(self.state,self.task,self.root);archive=Path(first['failed_response_path']);os.link(x.response_path,archive);x.response_path.unlink()
  shared={k:first[k] for k in ('key','policy','failed_response_path','failed_response_sha256','base_claim_sha256','request_sha256','original_permit_sha256')}
  sidecar=self.d/'preflight_resume_permit.json';queue=self.root/'rpa/rpa_queue';once=self.root/'rpa/approved_background_retry_claims';b=self.b
  permit={'schema':'factory.approved-background-retry-preflight-resume.v1','action':C.PREFLIGHT_RESUME_ACTION,**shared,'binding':b,'max_submissions':1,'no_new_reservation':True,
   'identity':b['new_identity'],'execution_id':b['new_execution_id'],'once_key':b['once_key'],'consent_id':b['consent_id'],'task_id':b['task_id'],'prompt_id':b['prompt_id'],
   'request_path':b['new_request_path'],'original_permit_path':str(self.d/'approved_background_retry_permit.json'),
   'base_claim_path':str(queue/(b['new_execution_id']+'.claim.json')),'once_claim_path':str(once/(b['once_key']+'.claim.json')),'once_claim_sha256':first['base_claim_sha256']}
  joint.write(sidecar,permit);resume={**shared,'status':'PENDING','permit_path':str(sidecar),'permit_sha256':joint.sha(sidecar)}
  self.task['context']['production']['explicit_background_retry']['preflight_resume']=resume
  claim_path=once/(b['once_key']+'.preflight-resume.claim.json');claim={'schema':'factory.approved-background-retry-preflight-resume-claim.v1','action':C.PREFLIGHT_RESUME_ACTION,
   'policy':C.PREFLIGHT_RESUME_POLICY,'key':first['key'],'identity':b['new_identity'],'execution_id':b['new_execution_id'],
   'once_key':b['once_key'],'consent_id':b['consent_id'],'task_id':b['task_id'],'prompt_id':b['prompt_id'],
   'request_path':b['new_request_path'],'request_sha256':first['request_sha256'],'permit_path':str(sidecar),'permit_sha256':joint.sha(sidecar),
   'failed_response_path':first['failed_response_path'],'failed_response_sha256':first['failed_response_sha256'],
   'original_claim_path':str(queue/(b['new_execution_id']+'.claim.json')),'original_claim_sha256':first['base_claim_sha256'],
   'original_once_claim_path':str(once/(b['once_key']+'.claim.json')),'original_once_claim_sha256':first['base_claim_sha256'],
   'max_submissions':1,'no_new_reservation':True}
  joint.write(claim_path,claim)
  prior={'key':first['key'],'policy':C.PREFLIGHT_RESUME_POLICY,'permit_path':str(sidecar),'permit_sha256':joint.sha(sidecar),
   'claim_path':str(claim_path),'claim_sha256':joint.sha(claim_path),'failed_response_path':first['failed_response_path'],'failed_response_sha256':first['failed_response_sha256']}
  response=json.loads(archive.read_bytes());response.update(handler_sha256=C.GUARD_FAILED_HANDLER,error_code='EXPLICIT_RETRY_RESULT_UNCONFIRMED',
   error='ValueError: RPA_BUSINESS_REQUEST_UNCONFIRMED',preflight_resume=prior)
  self.response=self.d/'rpa_response.json';joint.write(self.response,response)
  p=patch.object(C,'GUARD_FAILED_RESPONSE_SHA',joint.sha(self.response));p.start();self.addCleanup(p.stop)
 def test_dual_zero_evidence_and_denial(self):
  proof=C.zero_submit_guard_proof(self.state,self.task,storage_root=self.root);self.assertIsNotNone(proof)
  self.assertEqual(proof['execution_id'],self.b['new_execution_id']);self.assertEqual(proof['response_sha256'],joint.sha(self.response))
  for name in ('submission_once.json','rpa_submit_receipt.json','background.png','dom_evidence.json'):
   marker=self.d/name;marker.write_text('x');self.assertIsNone(C.zero_submit_guard_proof(self.state,self.task,storage_root=self.root));marker.unlink()
  response=self.response.read_bytes();x=json.loads(response);x['external_submission_count']=1;joint.write(self.response,x)
  self.assertIsNone(C.zero_submit_guard_proof(self.state,self.task,storage_root=self.root));self.response.write_bytes(response)
  self.state['runs'].append({'id':'other-unknown','task_id':'task-1','stage':'background','status':'waiting_review','error_code':'UNKNOWN_EXTERNAL_REQUEST'})
  self.assertIsNone(C.zero_submit_guard_proof(self.state,self.task,storage_root=self.root))
 def test_authorized_transition_and_guard_sidecar(self):
  proof=C.guard_failure_evidence(self.state,self.task,self.root);archive=Path(proof['failed_response_path'])
  record=self.task['context']['production']['explicit_background_retry'];record['guard_resume']={**proof,'status':'AUTHORIZED'}
  self.assertIsNone(C.authorized_guard_resume_proof(self.state,self.task,storage_root=self.root))
  os.link(self.response,archive);self.response.unlink()
  self.assertIsNotNone(C.authorized_guard_resume_proof(self.state,self.task,storage_root=self.root))
  sidecar=self.d/'guard_resume_permit.json';permit={'schema':'factory.approved-background-retry-guard-resume.v1','action':C.GUARD_RESUME_ACTION,**proof,'max_submissions':1,'no_new_reservation':True}
  joint.write(sidecar,permit);record['guard_resume'].update(status='PENDING',permit_path=str(sidecar),permit_sha256=joint.sha(sidecar))
  self.assertEqual(C.validate_guard_resume(self.b['new_request_path'],self.b,expected_guard=record['guard_resume'],require_unsubmitted=True)['key'],proof['key'])
  marker=self.d/'submission_once.json';marker.write_text('{}')
  with self.assertRaises(ValueError):C.validate_guard_resume(self.b['new_request_path'],self.b,expected_guard=record['guard_resume'],require_unsubmitted=True)
  self.assertEqual(C.validate_guard_resume(self.b['new_request_path'],self.b,expected_guard=record['guard_resume'])['key'],proof['key'])
if __name__=='__main__':unittest.main()
