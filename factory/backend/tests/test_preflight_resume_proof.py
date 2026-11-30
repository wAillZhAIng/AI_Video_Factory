"""Isolated zero-send proof and immutable failure/sidecar validation."""
import copy,hashlib,importlib.util,json,os,unittest
from pathlib import Path
from unittest.mock import patch
import test_bg10_service_joint as joint
P=Path(__file__).resolve().parents[1]/'app/integrations/explicit_background_retry.py'
spec=importlib.util.spec_from_file_location('preflight_contract_test',P);C=importlib.util.module_from_spec(spec);spec.loader.exec_module(C)
class PreflightProofTests(unittest.TestCase):
 def setUp(self):
  patcher=patch.object(joint,'C',C);patcher.start();self.addCleanup(patcher.stop)
  self.j=joint.JointTests('runTest');self.j.setUp();self.addCleanup(self.j.doCleanups)
  j=self.j;self.state=j.state;self.task=j.task;self.b=j.b;self.d=Path(self.b['new_request_path']).parent
  for n in ('submission_once.json','rpa_submit_receipt.json','background.png','dom_evidence.json','rpa_response.json'):
   (self.d/n).unlink(missing_ok=True)
  claim_path=(j.f.queue/(self.b['new_execution_id']+'.claim.json')).resolve();once_path=(j.f.rpa/'approved_background_retry_claims'/(self.b['once_key']+'.claim.json')).resolve()
  raw=claim_path.read_bytes();claim=json.loads(raw);sha=lambda p:hashlib.sha256(Path(p).read_bytes()).hexdigest()
  response={'schema':'factory.approved-background-retry-result.v1','status':'UNKNOWN','action':C.ACTION,
    **{k:claim[k] for k in ('identity','execution_id','once_key','consent_id','task_id','prompt_id','original_execution_id','instruction_sha256','conversation_url')},
    'capture_policy':'approved-background-retry-new-turn-v1','handler_sha256':C.PREFLIGHT_FAILED_HANDLER,
    'external_submission_count':0,'billing_status':'UNCONFIRMED','request_path':claim['request_path'],'request_sha256':claim['request_sha256'],
    'permit_path':claim['permit_path'],'permit_sha256':claim['permit_sha256'],'claim_path':str(claim_path),'claim_sha256':sha(claim_path),
    'once_claim_path':str(once_path),'once_claim_sha256':sha(once_path),'error_code':'EXPLICIT_RETRY_PREFLIGHT_CHANGED','error':'OperationalError: database is locked'}
  self.response_path=self.d/'rpa_response.json';joint.write(self.response_path,response)
  self.original_bytes=self.response_path.read_bytes();r=self.task['context']['production']['explicit_background_retry'];r['status']='UNKNOWN'
  self.run=next(x for x in self.state['runs'] if x['id']==self.b['new_run_id']);self.run.update(status='waiting_review',error_code='UNKNOWN_EXTERNAL_REQUEST',pid=None,error_message='新请求结果未知；保留原记录，不自动再次发送')
 def test_real_shape_zero_proof_and_safety_denials(self):
  proof=C.zero_submit_preflight_proof(self.state,self.task,storage_root=self.j.root);self.assertIsNotNone(proof)
  self.assertEqual(proof['execution_id'],self.b['new_execution_id']);self.assertEqual(proof['response_sha256'],hashlib.sha256(self.original_bytes).hexdigest())
  for name in ('submission_once.json','rpa_submit_receipt.json','background.png','dom_evidence.json'):
   marker=self.d/name;marker.write_text('x');self.assertIsNone(C.zero_submit_preflight_proof(self.state,self.task,storage_root=self.j.root));marker.unlink()
  for mut in (lambda x:x.update(external_submission_count=1),lambda x:x.update(error='OperationalError: other'),lambda x:x.update(handler_sha256='f'*64)):
   data=json.loads(self.original_bytes);mut(data);joint.write(self.response_path,data);self.assertIsNone(C.zero_submit_preflight_proof(self.state,self.task,storage_root=self.j.root))
  self.response_path.write_bytes(self.original_bytes)
  self.state['runs'].append({'id':'other-unknown','task_id':'task-1','stage':'background','status':'waiting_review','error_code':'UNKNOWN_EXTERNAL_REQUEST'})
  self.assertIsNone(C.zero_submit_preflight_proof(self.state,self.task,storage_root=self.j.root))
 def test_authorized_archive_transition_is_readonly_and_never_bypasses_markers(self):
  proof=C.preflight_failure_evidence(self.state,self.task,self.j.root);archive=Path(proof['failed_response_path'])
  record=self.task['context']['production']['explicit_background_retry'];record['preflight_resume']={**proof,'status':'AUTHORIZED'}
  self.assertIsNone(C.authorized_preflight_resume_proof(self.state,self.task,storage_root=self.j.root))
  os.link(self.response_path,archive);self.response_path.unlink()
  actual=C.authorized_preflight_resume_proof(self.state,self.task,storage_root=self.j.root);self.assertIsNotNone(actual)
  self.assertEqual(actual['response_sha256'],hashlib.sha256(self.original_bytes).hexdigest())
  for name in ('submission_once.json','rpa_submit_receipt.json','background.png','preflight_resume_permit.json'):
   marker=self.d/name;marker.write_text('x');self.assertIsNone(C.authorized_preflight_resume_proof(self.state,self.task,storage_root=self.j.root));marker.unlink()
  self.assertEqual(archive.read_bytes(),self.original_bytes)
 def test_archived_failure_and_sidecar_match_without_reopening_send(self):
  b=self.b;proof=C.preflight_failure_evidence(self.state,self.task,self.j.root);archive=Path(proof['failed_response_path']);os.link(self.response_path,archive);self.response_path.unlink()
  shared={k:proof[k] for k in ('key','policy','failed_response_path','failed_response_sha256','base_claim_sha256','request_sha256','original_permit_sha256')}
  sidecar=self.d/'preflight_resume_permit.json';queue=self.j.root/'rpa/rpa_queue';once=self.j.root/'rpa/approved_background_retry_claims'
  permit={'schema':'factory.approved-background-retry-preflight-resume.v1','action':C.PREFLIGHT_RESUME_ACTION,**shared,'binding':b,'max_submissions':1,'no_new_reservation':True,
   'identity':b['new_identity'],'execution_id':b['new_execution_id'],'once_key':b['once_key'],'consent_id':b['consent_id'],'task_id':b['task_id'],'prompt_id':b['prompt_id'],
   'request_path':b['new_request_path'],'original_permit_path':str(self.d/'approved_background_retry_permit.json'),
   'base_claim_path':str(queue/(b['new_execution_id']+'.claim.json')),'once_claim_path':str(once/(b['once_key']+'.claim.json')),'once_claim_sha256':proof['base_claim_sha256']}
  joint.write(sidecar,permit);resume={**shared,'status':'PENDING','permit_path':str(sidecar),'permit_sha256':joint.sha(sidecar)}
  self.assertEqual(C.validate_preflight_resume(b['new_request_path'],b,expected_resume=resume,require_unsubmitted=True)['key'],proof['key'])
  (self.d/'submission_once.json').write_text('{}')
  with self.assertRaises(ValueError):C.validate_preflight_resume(b['new_request_path'],b,expected_resume=resume,require_unsubmitted=True)
  self.assertEqual(C.validate_preflight_resume(b['new_request_path'],b,expected_resume=resume,require_unsubmitted=False)['key'],proof['key'])
  permit['no_new_reservation']=False;joint.write(sidecar,permit)
  with self.assertRaises(ValueError):C.validate_preflight_resume(b['new_request_path'],b,expected_resume=resume)
if __name__=='__main__':unittest.main()
