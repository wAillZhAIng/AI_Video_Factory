"""One-click service with actual shared two-failure receipt contract, isolated files."""
import asyncio,copy,sys,unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch
import test_bg10_guard_resume_service as service
import test_guard_resume_proof as proof

class GuardServiceContractTests(unittest.IsolatedAsyncioTestCase):
 async def asyncSetUp(self):
  self.f=proof.GuardProofTests('runTest');self.f.setUp();self.addCleanup(self.f.doCleanups)
  self.c=proof.C;self.repo=service.Repo(self.f.state)
  self.s=service.M.ProductionService.__new__(service.M.ProductionService);self.s.repository=self.repo;self.s.settings=SimpleNamespace(storage_root=self.f.root);self.s.start_lock=asyncio.Lock()
  self.s._guard_resume_global_gate=lambda *a,**kw:True;self.s._existing_background_consumer_ready=lambda:True
  for p in [patch.dict(sys.modules,{'app.integrations.explicit_background_retry':self.c}),patch('app.integrations.explicit_background_retry',self.c,create=True),patch.object(service.M,'audit',lambda *a,**kw:None)]:p.start();self.addCleanup(p.stop)
 async def test_dual_receipt_replayed_and_one_click_no_reclaim(self):
  state=self.repo.state();task=next(t for t in state['tasks'] if t['id']==self.f.b['task_id']);p=self.c.guard_failure_evidence(state,task,self.f.root)
  old=copy.deepcopy(next(r for r in state['runs'] if r['id']==p['run_id']));first_permit=Path(p['prior_permit_path']).read_bytes();first_claim=Path(p['prior_claim_path']).read_bytes()
  ledger=self.f.old.j.f.ledger.read_bytes();queue=sorted(x.name for x in self.f.old.j.f.queue.iterdir())
  out=await self.s._resume_explicit_bg10_guard(p['task_id'],{'guard_key':p['key'],'run_id':p['run_id'],'action':'RESUME_EXPLICIT_BG10_GUARD','stage':'background'})
  result=self.repo.state();task=next(t for t in result['tasks'] if t['id']==p['task_id']);record=task['context']['production']['explicit_background_retry'];guard=record['guard_resume']
  self.assertTrue(out['accepted']);self.assertEqual(guard['old_run_snapshot'],old);self.assertEqual(guard['status'],'PENDING')
  self.assertEqual(self.c.validate_guard_resume(p['request_path'],p['binding'],expected_guard=guard,require_pending=True,require_unsubmitted=True)['key'],p['key'])
  self.assertEqual(Path(p['prior_permit_path']).read_bytes(),first_permit);self.assertEqual(Path(p['prior_claim_path']).read_bytes(),first_claim)
  self.assertEqual(self.f.old.j.f.ledger.read_bytes(),ledger);self.assertEqual(sorted(x.name for x in self.f.old.j.f.queue.iterdir()),queue)
  self.assertEqual(next(r for r in result['runs'] if r['id']==p['run_id'])['status'],'queued')
