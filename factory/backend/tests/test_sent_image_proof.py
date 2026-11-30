"""Synthetic postsend closed receipt + previous two immutable chains."""
import importlib.util,json,os,unittest
from pathlib import Path
from unittest.mock import patch
import test_bg10_service_joint as joint
import test_guard_resume_proof as prior
P=Path(__file__).resolve().parents[1]/'app/integrations/explicit_background_retry.py'
spec=importlib.util.spec_from_file_location('sent_contract_under_test',P);C=importlib.util.module_from_spec(spec);spec.loader.exec_module(C)
class SentImageProofTests(unittest.TestCase):
 def setUp(self):
  pc=patch.object(prior,'C',C);pc.start();self.addCleanup(pc.stop)
  self.old=prior.GuardProofTests('runTest');self.old.setUp();self.addCleanup(self.old.doCleanups)
  self.state=self.old.state;self.task=self.old.task;self.b=self.old.b;self.d=self.old.d;self.root=self.old.root
  b=self.b;p=C.guard_failure_evidence(self.state,self.task,self.root);archive=Path(p['failed_response_path']);os.link(self.old.response,archive);self.old.response.unlink()
  sidecar=self.d/'guard_resume_permit.json';permit={'schema':'factory.approved-background-retry-guard-resume.v1','action':C.GUARD_RESUME_ACTION,**p,'max_submissions':1,'no_new_reservation':True}
  joint.write(sidecar,permit);guard={**p,'status':'PENDING','permit_path':str(sidecar),'permit_sha256':joint.sha(sidecar)}
  self.task['context']['production']['explicit_background_retry']['guard_resume']=guard
  claims=self.root/'rpa/approved_background_retry_claims';base=self.root/'rpa/rpa_queue'/(b['new_execution_id']+'.claim.json');once=claims/(b['once_key']+'.claim.json');gclaim=claims/(b['once_key']+'.guard-resume.claim.json')
  gdata={'schema':'factory.approved-background-retry-guard-resume-claim.v1','action':C.GUARD_RESUME_ACTION,'policy':C.GUARD_RESUME_POLICY,'key':p['key'],
    'identity':b['new_identity'],'execution_id':b['new_execution_id'],'once_key':b['once_key'],'consent_id':b['consent_id'],'task_id':b['task_id'],'prompt_id':b['prompt_id'],
    'request_path':b['new_request_path'],'request_sha256':p['request_sha256'],'permit_path':str(sidecar),'permit_sha256':joint.sha(sidecar),
    'failed_response_path':p['failed_response_path'],'failed_response_sha256':p['failed_response_sha256'],'original_claim_path':str(base),'original_claim_sha256':p['base_claim_sha256'],
    'original_once_claim_path':str(once),'original_once_claim_sha256':p['base_claim_sha256'],'max_submissions':1,'no_new_reservation':True,
    **{k:p[k] for k in ('prior_resume_key','prior_permit_path','prior_permit_sha256','prior_claim_path','prior_claim_sha256','prior_failed_response_path','prior_failed_response_sha256')}}
  joint.write(gclaim,gdata);previous=json.loads(archive.read_text());guard_response={'key':p['key'],'policy':C.GUARD_RESUME_POLICY,'permit_path':str(sidecar),'permit_sha256':joint.sha(sidecar),'claim_path':str(gclaim),'claim_sha256':joint.sha(gclaim),'failed_response_path':str(archive),'failed_response_sha256':joint.sha(archive)}
  request=json.loads(Path(b['new_request_path']).read_text());intent={'schema':'factory.approved-background-retry-submission.v1','status':'CLICK_INTENT',
    **{k:request[k] for k in ('action','identity','execution_id','once_key','consent_id','task_id','prompt_id')},
    'request_sha256':previous['request_sha256'],'permit_sha256':previous['permit_sha256'],'claim_sha256':previous['claim_sha256'],
    'draft_sha256':b['instruction_sha256'],'max_submissions':1,'baseline':{'url':b['conversation_url'],'turn_keys':['old0','anchor'],'duplicate_turn_keys':False,'matches':[]},
    'preflight_resume_key':previous['preflight_resume']['key'],'preflight_resume_claim_sha256':previous['preflight_resume']['claim_sha256'],
    'guard_resume_key':p['key'],'guard_resume_claim_sha256':joint.sha(gclaim)}
  self.intent=self.d/'submission_once.json';joint.write(self.intent,intent);intent_sha=joint.sha(self.intent)
  response={**previous,'handler_sha256':C.IMAGE_RECOVERY_FAILED_HANDLER,'error_code':'EXPLICIT_RETRY_RESULT_UNCONFIRMED',
    'error':'ValueError: EXPLICIT_RETRY_HISTORY_UNCONFIRMED','external_submission_count':1,'guard_resume':guard_response,
    'submission_intent_path':str(self.intent),'submission_intent_sha256':intent_sha}
  self.response=self.d/'rpa_response.json';joint.write(self.response,response)
  for attr,value in (('IMAGE_RECOVERY_FAILED_RESPONSE_SHA',joint.sha(self.response)),('IMAGE_RECOVERY_INTENT_SHA',intent_sha)):
   pp=patch.object(C,attr,value);pp.start();self.addCleanup(pp.stop)
 def test_terminal_sent_proof_and_no_false_resolution(self):
  proof=C.sent_image_recovery_proof(self.state,self.task,storage_root=self.root);self.assertIsNotNone(proof)
  self.assertEqual(proof['intent_sha256'],joint.sha(self.intent));self.assertEqual(proof['response_sha256'],joint.sha(self.response))
  self.assertEqual(self.task['context']['production']['explicit_background_retry']['status'],'UNKNOWN')
  self.assertIsNone(C.reconciled_explicit_background_retry(self.state,self.task,storage_root=self.root))
  for name in ('rpa_submit_receipt.json','rpa_image_recovery_ack.json','background.png','dom_evidence.json','image_recovery_permit.json'):
   p=self.d/name;p.write_text('{}');self.assertIsNone(C.sent_image_recovery_proof(self.state,self.task,storage_root=self.root));p.unlink()
 def test_postsend_fields_and_original_intent_cannot_be_forged(self):
  raw=self.response.read_bytes()
  for change in ({'external_submission_count':0},{'handler_sha256':'f'*64},{'error':'different'}):
   x=json.loads(raw);x.update(change);joint.write(self.response,x)
   self.assertIsNone(C.sent_image_recovery_proof(self.state,self.task,storage_root=self.root))
  self.response.write_bytes(raw);self.intent.write_text('{}');self.assertIsNone(C.sent_image_recovery_proof(self.state,self.task,storage_root=self.root))
if __name__=='__main__':unittest.main()
