"""Local only guard continuation: preserve two prior failures and one budget."""
import asyncio,copy,hashlib,importlib.util,json,sys,tempfile,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
PATH=Path(__file__).resolve().parents[1]/'app/integrations/production_service.py'
spec=importlib.util.spec_from_file_location('staged_image_production',PATH);M=importlib.util.module_from_spec(spec);spec.loader.exec_module(M)
class Repo:
 def __init__(self,s):self.s=s;self.writes=0
 def state(self):return copy.deepcopy(self.s)
 def mutate(self,fn):
  x=copy.deepcopy(self.s);value=fn(x);self.s=x;self.writes+=1;return value
class ImageRecoveryTests(unittest.IsolatedAsyncioTestCase):
 async def asyncSetUp(self):
  tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup);self.root=Path(tmp.name).resolve();self.d=self.root/'rpa/approved_background_retries/task/once/exec';self.d.mkdir(parents=True)
  self.q=self.root/'rpa/rpa_queue';self.q.mkdir(parents=True);self.claims=self.root/'rpa/approved_background_retry_claims';self.claims.mkdir()
  self.req=self.d/'background_image_request.json';self.req.write_text('{}');self.response=self.d/'rpa_response.json';self.response.write_text('{"status":"UNKNOWN"}')
  self.archive=self.d/('rpa_response_history_unconfirmed_'+hashlib.sha256(self.response.read_bytes()).hexdigest()[:16]+'.json')
  self.first=self.d/'preflight_resume_permit.json';self.first.write_text('{"first":"preserve"}')
  self.binding={'new_request_path':str(self.req),'new_run_id':'new-run','new_execution_id':'e'*32,'new_identity':'a'*64,'once_key':'b'*64,'consent_id':'consent','prompt_id':'prompt','original_run_id':'old-run'}
  self.proof={'key':'c'*64,'policy':'bg10-same-intent-retained-tail-image-recovery-v1','failed_response_path':str(self.archive),'failed_response_sha256':hashlib.sha256(self.response.read_bytes()).hexdigest(),'original_response_path':str(self.response),'prior_resume_key':'d'*64,'prior_permit_path':str(self.first),'prior_permit_sha256':hashlib.sha256(self.first.read_bytes()).hexdigest(),'prior_claim_path':'priorclaim','prior_claim_sha256':'e'*64,'prior_failed_response_path':'firstarchive','prior_failed_response_sha256':'f'*64,'request_sha256':'1'*64,'original_permit_sha256':'2'*64,'base_claim_sha256':'3'*64,'identity':'a'*64,'request_path':str(self.req),'binding':self.binding,'run_id':'new-run','execution_id':'e'*32,'once_key':'b'*64,'consent_id':'consent','task_id':'task','prompt_id':'prompt'}
  self.state={'tasks':[{'id':'task','context':{'production':{'explicit_background_retry':{'status':'UNKNOWN','binding':self.binding,'preflight_resume':{'status':'PENDING','keep':'first'}}}}}], 'runs':[{'id':'old-run','task_id':'task','status':'waiting_review','error_code':'UNKNOWN_EXTERNAL_REQUEST'},{'id':'new-run','task_id':'task','status':'waiting_review','error_code':'UNKNOWN_EXTERNAL_REQUEST','logs':['second failure']}],'audits':[]}
  self.repo=Repo(self.state);self.s=M.ProductionService.__new__(M.ProductionService);self.s.repository=self.repo;self.s.settings=SimpleNamespace(storage_root=self.root);self.s.start_lock=asyncio.Lock();self.s._image_recovery_global_gate=lambda *a,**k:True;self.s._existing_background_consumer_ready=lambda:True
  self.fake=SimpleNamespace(sent_image_recovery_proof=lambda *a,**k:copy.deepcopy(self.proof),authorized_image_recovery_proof=lambda *a,**k:copy.deepcopy(self.proof))
  for p in [patch.dict(sys.modules,{'app.integrations.explicit_background_retry':self.fake}),patch('app.integrations.explicit_background_retry',self.fake,create=True),patch.object(M,'audit',lambda *a,**k:None)]:p.start();self.addCleanup(p.stop)
  self.plan={'image_recovery_key':'c'*64,'run_id':'new-run','action':'RECOVER_EXPLICIT_BG10_IMAGE','stage':'background'}
 async def test_reuses_same_run_records_receipt_before_publishing(self):
  old=copy.deepcopy(self.state['runs']);out=await self.s._queue_explicit_bg10_image_recovery('task',self.plan)
  self.assertTrue(out['accepted']);self.assertEqual(out['run_id'],'new-run');self.assertEqual(out['execution_id'],'e'*32)
  self.assertEqual(self.repo.s['runs'][0],old[0]);self.assertEqual(len(self.repo.s['runs']),len(old));self.assertEqual(self.repo.s['runs'][1]['status'],'queued')
  production=self.repo.s['tasks'][0]['context']['production'];record=production['explicit_background_retry']
  self.assertEqual(record['image_recovery']['old_run_snapshot'],old[1]);self.assertEqual(record['preflight_resume'],{'status':'PENDING','keep':'first'})
  self.assertEqual(record['status'],'PENDING_IMAGE_RECOVERY');self.assertEqual(record['image_recovery']['status'],'PENDING')
  self.assertEqual(self.first.read_text(),'{"first":"preserve"}');self.assertEqual(self.archive.read_text(),'{"status":"UNKNOWN"}');self.assertFalse(self.response.exists())
  self.assertEqual(production['one_click_repair'],out['repair_receipt']);self.assertTrue(production['one_click_repair']['accepted'])
  permit=json.loads((self.d/'image_recovery_permit.json').read_text());self.assertEqual(permit['key'],'c'*64);self.assertTrue(permit['no_new_reservation']);self.assertEqual(list(self.q.iterdir()),[])
 async def test_changed_authorization_after_archive_holds_and_does_not_publish(self):
  self.fake.authorized_image_recovery_proof=lambda *a,**k:None
  with self.assertRaises(M.HTTPException):await self.s._queue_explicit_bg10_image_recovery('task',self.plan)
  record=self.repo.s['tasks'][0]['context']['production']['explicit_background_retry'];self.assertEqual(record['status'],'UNKNOWN');self.assertEqual(record['image_recovery']['status'],'UNKNOWN')
  self.assertTrue(self.archive.is_file());self.assertFalse((self.d/'image_recovery_permit.json').exists())
 async def test_unresolved_other_ticket_before_mutation_blocks(self):
  before=copy.deepcopy(self.repo.s)
  def deny(*a,**k):raise M.HTTPException(409,'OTHER_UNCONFIRMED_TICKET')
  self.s._image_recovery_global_gate=deny
  with self.assertRaises(M.HTTPException):await self.s._queue_explicit_bg10_image_recovery('task',self.plan)
  self.assertEqual(self.repo.s,before);self.assertTrue(self.response.is_file());self.assertFalse(self.archive.exists())
 async def test_unresolved_other_ticket_during_authorized_stage_holds(self):
  def gate(*a,**kw):
   if kw.get('authorized'):raise M.HTTPException(409,'OTHER_UNCONFIRMED_TICKET')
  self.s._image_recovery_global_gate=gate
  with self.assertRaises(M.HTTPException):await self.s._queue_explicit_bg10_image_recovery('task',self.plan)
  self.assertEqual(self.repo.s['tasks'][0]['context']['production']['explicit_background_retry']['image_recovery']['status'],'UNKNOWN')
  self.assertFalse((self.d/'image_recovery_permit.json').exists())

 async def test_sidecar_publication_failure_corrects_previously_saved_receipt(self):
  real_link=M.os.link
  def fail_second(src,dst):
   if Path(dst).name=='image_recovery_permit.json':raise OSError('isolated publication error')
   return real_link(src,dst)
  with patch.object(M.os,'link',side_effect=fail_second):
   with self.assertRaises(OSError):await self.s._queue_explicit_bg10_image_recovery('task',self.plan)
  p=self.repo.s['tasks'][0]['context']['production'];self.assertFalse(p['one_click_repair']['accepted'])
  self.assertEqual(p['one_click_repair']['status'],'WAITING_MANUAL');self.assertEqual(p['explicit_background_retry']['status'],'UNKNOWN')
  self.assertFalse((self.d/'image_recovery_permit.json').exists())
 async def test_repair_endpoint_does_not_take_extra_write_after_sidecar(self):
  self.s.repair_plan=lambda _:dict(self.plan,status='READY_TO_REPAIR',can_auto_repair=True)
  out=await self.s.repair('task')
  self.assertTrue(out['accepted']);self.assertTrue((self.d/'image_recovery_permit.json').is_file())
  self.assertEqual(self.repo.writes,2);self.assertEqual(out['repair_receipt'],self.repo.s['tasks'][0]['context']['production']['one_click_repair'])
 async def test_second_click_cannot_rearm_consumed_strategy(self):
  def only_first(state,task,*_,**__):
   record=task['context']['production']['explicit_background_retry']
   if record.get('image_recovery'):raise ValueError('already used')
   return copy.deepcopy(self.proof)
  self.fake.sent_image_recovery_proof=only_first
  await self.s._queue_explicit_bg10_image_recovery('task',self.plan)
  before=copy.deepcopy(self.repo.s)
  with self.assertRaises(ValueError):await self.s._queue_explicit_bg10_image_recovery('task',self.plan)
  self.assertEqual(self.repo.s,before);self.assertEqual(len(self.repo.s['runs']),2)
 async def test_unknown_lookup_result_is_terminal_no_repeat(self):
  b=self.binding;record=self.repo.s['tasks'][0]['context']['production']['explicit_background_retry']
  record.update(status='PENDING_IMAGE_RECOVERY',image_recovery={'status':'PENDING','key':'c'*64})
  self.repo.s['runs'][1].update(status='queued',error_code=None)
  self.response.write_text(json.dumps({'schema':'factory.approved-background-retry-result.v1','action':'approved_background_retry',
   'identity':b['new_identity'],'execution_id':b['new_execution_id'],'once_key':b['once_key'],'consent_id':b['consent_id'],
   'task_id':'task','prompt_id':b['prompt_id'],'status':'UNKNOWN','image_recovery':{'key':'c'*64}}))
  await self.s._observe_explicit_bg10_image_recovery(self.repo.state())
  record=self.repo.s['tasks'][0]['context']['production']['explicit_background_retry']
  self.assertEqual(record['status'],'UNKNOWN');self.assertEqual(record['image_recovery']['status'],'UNKNOWN');self.assertEqual(self.repo.s['runs'][1]['status'],'waiting_review')
  before=copy.deepcopy(self.repo.s);await self.s._observe_explicit_bg10_image_recovery(self.repo.state());self.assertEqual(self.repo.s,before)
