"""Same-run recovery with real shared receipt validators and temporary media."""
import asyncio,copy,json,sys,unittest
from types import SimpleNamespace
from unittest.mock import patch
import test_bg10_preflight_service as service
import test_preflight_resume_proof as proof

class SharedContractTests(unittest.IsolatedAsyncioTestCase):
 async def asyncSetUp(self):
  self.fixture=proof.PreflightProofTests('runTest');self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
  self.c=proof.C;self.j=self.fixture.j;self.repo=service.Repo(self.fixture.state)
  self.s=service.M.ProductionService.__new__(service.M.ProductionService)
  self.s.repository=self.repo;self.s.settings=SimpleNamespace(storage_root=self.j.root);self.s.start_lock=asyncio.Lock()
  self.s._preflight_resume_global_gate=lambda *a,**kw: True
  self.s._existing_background_consumer_ready=lambda:True
  self.patches=[patch.dict(sys.modules,{'app.integrations.explicit_background_retry':self.c}),patch('app.integrations.explicit_background_retry',self.c,create=True),patch.object(service.M,'audit',lambda *a,**kw:None)]
  for p in self.patches:p.start();self.addCleanup(p.stop)
 async def test_sqlite_runtime_replays_both_stages_of_same_local_failure(self):
  import test_bg10_service_joint as joint
  from pathlib import Path
  import os
  h=joint.load('factory_shadowbot_chatgpt');r=joint.load('shadowbot_runtime_repair')
  old=self.j.old;old.state=self.fixture.state;old.persist()
  with patch.object(h,'FACTORY_ROOT',self.j.root),patch.object(h,'_explicit_retry_contract',return_value=self.c),patch.object(r,'_explicit_retry_desktop',return_value=h):
   first=r._zero_submit_preflight_maintenance(self.j.root,self.fixture.b['task_id'])
   self.assertIsNotNone(first);self.assertEqual(first['execution_id'],self.fixture.b['new_execution_id'])
   record=self.fixture.task['context']['production']['explicit_background_retry']
   record['preflight_resume']={**first,'status':'AUTHORIZED'}
   archive=Path(first['failed_response_path']);os.link(self.fixture.response_path,archive);self.fixture.response_path.unlink();old.persist()
   self.assertIsNone(r._zero_submit_preflight_maintenance(self.j.root,self.fixture.b['task_id']))
   authorized=r._zero_submit_preflight_maintenance(self.j.root,self.fixture.b['task_id'],_authorized=True)
   self.assertIsNotNone(authorized);self.assertEqual(authorized['claim_sha256'],first['claim_sha256'])
   (self.fixture.d/'submission_once.json').write_text('{}')
   self.assertIsNone(r._zero_submit_preflight_maintenance(self.j.root,self.fixture.b['task_id'],_authorized=True))
 async def test_same_run_full_shared_receipt_replay(self):
  state=self.repo.state();task=next(t for t in state['tasks'] if t['id']==self.fixture.b['task_id']);p=self.c.preflight_failure_evidence(state,task,self.j.root)
  old=copy.deepcopy(next(r for r in state['runs'] if r['id']==p['run_id']))
  out=await self.s._resume_explicit_bg10_preflight(p['task_id'],{'preflight_key':p['key'],'run_id':p['run_id']})
  final=self.repo.state();task=next(t for t in final['tasks'] if t['id']==p['task_id']);record=task['context']['production']['explicit_background_retry'];resume=record['preflight_resume']
  self.assertTrue(out['accepted']);self.assertEqual(resume['old_run_snapshot'],old)
  self.assertEqual(record['status'],'PENDING_SUBMISSION');self.assertEqual(resume['status'],'PENDING')
  self.assertEqual(self.c.validate_preflight_resume(self.fixture.b['new_request_path'],self.fixture.b,expected_resume=resume,require_pending=True,require_unsubmitted=True)['key'],p['key'])
  self.assertEqual(next(r for r in final['runs'] if r['id']==p['run_id'])['status'],'queued')
  self.assertEqual(self.fixture.original_bytes,__import__('pathlib').Path(p['failed_response_path']).read_bytes())

if __name__=='__main__':unittest.main()
