"""Isolated zero-send same-execution service control; no SDK or provider."""
import asyncio,copy,hashlib,importlib.util,json,sys,tempfile,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

PATH=Path(__file__).resolve().parents[1]/'app/integrations/production_service.py'
spec=importlib.util.spec_from_file_location('staged_preflight_production',PATH);M=importlib.util.module_from_spec(spec);spec.loader.exec_module(M)
class Repo:
 def __init__(self,s):self.s=s
 def state(self):return copy.deepcopy(self.s)
 def mutate(self,fn):
  x=copy.deepcopy(self.s);value=fn(x);self.s=x;return value

class PreflightServiceTests(unittest.IsolatedAsyncioTestCase):
 async def asyncSetUp(self):
  tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup);self.root=Path(tmp.name).resolve();self.d=self.root/'rpa/approved_background_retries/task/once/exec';self.d.mkdir(parents=True)
  self.queue=self.root/'rpa/rpa_queue';self.queue.mkdir(parents=True);self.claims=self.root/'rpa/approved_background_retry_claims';self.claims.mkdir()
  self.req=self.d/'background_image_request.json';self.req.write_text('{}');self.response=self.d/'rpa_response.json';self.response.write_text('{"status":"UNKNOWN"}')
  self.binding={'new_request_path':str(self.req),'new_run_id':'new-run','new_execution_id':'e'*32,'new_identity':'i'*64,'once_key':'o'*64,'consent_id':'consent','prompt_id':'prompt','original_run_id':'old-run'}
  self.archive=self.d/('rpa_response_preflight_database_locked_'+hashlib.sha256(self.response.read_bytes()).hexdigest()[:16]+'.json')
  self.subset={'key':'k'*64,'policy':'bg10-same-claim-sqlite-preflight-resume-v1','failed_response_path':str(self.archive),'failed_response_sha256':hashlib.sha256(self.response.read_bytes()).hexdigest(),'base_claim_sha256':'c'*64,'request_sha256':'r'*64,'original_permit_sha256':'p'*64}
  self.proof={**self.subset,'task_id':'task','run_id':'new-run','execution_id':'e'*32,'once_key':'o'*64,'consent_id':'consent','prompt_id':'prompt','request_path':str(self.req),'identity':'i'*64,'binding':self.binding,'original_response_path':str(self.response)}
  self.state={'tasks':[{'id':'task','context':{'production':{'explicit_background_retry':{'status':'UNKNOWN','binding':self.binding}}}}],
   'runs':[{'id':'old-run','task_id':'task','status':'waiting_review','error_code':'UNKNOWN_EXTERNAL_REQUEST'},
           {'id':'new-run','task_id':'task','status':'waiting_review','error_code':'UNKNOWN_EXTERNAL_REQUEST','error_message':'original error','resource_info':{'preserve':'all'},'logs':['old log']}], 'audits':[]}
  self.repo=Repo(self.state);self.s=M.ProductionService.__new__(M.ProductionService);self.s.repository=self.repo;self.s.settings=SimpleNamespace(storage_root=self.root);self.s.start_lock=asyncio.Lock()
  self.s._preflight_resume_global_gate=lambda *_,**__:True;self.s._existing_background_consumer_ready=lambda:True
  self.fake=SimpleNamespace(PREFLIGHT_RESUME_ACTION='resume_approved_background_retry_preflight',preflight_failure_evidence=lambda *_:copy.deepcopy(self.proof),
    validate_retry_state=lambda *_:True,_preflight_original_receipt=lambda *_:copy.deepcopy(self.subset),
    authorized_preflight_resume_proof=lambda *_,**__:copy.deepcopy(self.proof))
  self.patches=[patch.dict(sys.modules,{'app.integrations.explicit_background_retry':self.fake}),patch('app.integrations.explicit_background_retry',self.fake,create=True),patch.object(M,'audit',lambda *a,**kw:None)]
  for p in self.patches:p.start();self.addCleanup(p.stop)
  self.plan={'preflight_key':'k'*64,'run_id':'new-run'}
 async def test_exact_zero_send_reuses_run_and_archives_before_sidecar(self):
  before=copy.deepcopy(self.state['runs']);out=await self.s._resume_explicit_bg10_preflight('task',self.plan)
  self.assertTrue(out['accepted']);self.assertEqual(out['run_id'],'new-run');self.assertEqual(out['execution_id'],'e'*32)
  self.assertEqual(self.repo.s['runs'][0],before[0]);self.assertEqual(self.repo.s['runs'][1]['status'],'queued')
  record=self.repo.s['tasks'][0]['context']['production']['explicit_background_retry'];resume=record['preflight_resume']
  self.assertEqual(resume['old_run_snapshot'],before[1]);self.assertEqual(resume['status'],'PENDING')
  self.assertEqual(self.archive.read_text(),'{"status":"UNKNOWN"}');self.assertFalse(self.response.exists())
  permit=json.loads((self.d/'preflight_resume_permit.json').read_text());self.assertEqual(permit['key'],'k'*64)
  self.assertEqual(permit['base_claim_sha256'],permit['once_claim_sha256']);self.assertTrue(permit['no_new_reservation'])
  self.assertEqual(list(self.queue.iterdir()),[])
 async def test_failure_after_archive_keeps_old_failure_snapshot_and_never_publishes(self):
  self.fake.validate_retry_state=lambda *_:(_ for _ in ()).throw(ValueError('changed approval'))
  with self.assertRaises(ValueError):await self.s._resume_explicit_bg10_preflight('task',self.plan)
  record=self.repo.s['tasks'][0]['context']['production']['explicit_background_retry']
  self.assertEqual(record['status'],'UNKNOWN');self.assertEqual(record['preflight_resume']['status'],'UNKNOWN')
  self.assertEqual(record['preflight_resume']['old_run_snapshot']['logs'],['old log']);self.assertTrue(self.archive.is_file())
  self.assertFalse((self.d/'preflight_resume_permit.json').exists());self.assertEqual(list(self.queue.iterdir()),[])
 async def test_global_other_unknown_blocks_before_any_mutation(self):
  before=copy.deepcopy(self.repo.s)
  def blocked(*_):raise M.HTTPException(409,'PREFLIGHT_RESUME_OTHER_TICKET')
  self.s._preflight_resume_global_gate=blocked
  with self.assertRaises(M.HTTPException):await self.s._resume_explicit_bg10_preflight('task',self.plan)
  self.assertEqual(self.repo.s,before);self.assertTrue(self.response.is_file())
  self.assertFalse(self.archive.exists());self.assertFalse((self.d/'preflight_resume_permit.json').exists())
 async def test_other_unknown_before_publication_rechecked_and_held(self):
  calls=[]
  def gate(*_,**kwargs):
   calls.append(kwargs.get('authorized',False))
   if kwargs.get('authorized'):raise M.HTTPException(409,'OTHER_UNCONFIRMED_TICKET')
   return True
  self.s._preflight_resume_global_gate=gate
  with self.assertRaises(M.HTTPException):await self.s._resume_explicit_bg10_preflight('task',self.plan)
  self.assertIn(True,calls);self.assertTrue(self.archive.is_file())
  record=self.repo.s['tasks'][0]['context']['production']['explicit_background_retry']
  self.assertEqual(record['preflight_resume']['status'],'UNKNOWN');self.assertEqual(record['status'],'UNKNOWN')
  self.assertFalse((self.d/'preflight_resume_permit.json').exists())
