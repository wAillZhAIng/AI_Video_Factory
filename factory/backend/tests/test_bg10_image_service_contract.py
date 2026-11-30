"""No real SDK: service dispatch replays real submitted/UNKNOWN evidence."""
import asyncio,copy,sys,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import test_bg10_image_recovery_service as service
import test_sent_image_proof as proof

class ImageServiceContract(unittest.IsolatedAsyncioTestCase):
 async def asyncSetUp(self):
  self.f=proof.SentImageProofTests('runTest');self.f.setUp();self.addCleanup(self.f.doCleanups)
  self.c=proof.C;self.repo=service.Repo(self.f.state)
  self.s=service.M.ProductionService.__new__(service.M.ProductionService);self.s.repository=self.repo;self.s.settings=SimpleNamespace(storage_root=self.f.root);self.s.start_lock=asyncio.Lock()
  self.s._image_recovery_global_gate=lambda *a,**kw:True;self.s._existing_background_consumer_ready=lambda:True
  for p in [patch.dict(sys.modules,{'app.integrations.explicit_background_retry':self.c}),patch('app.integrations.explicit_background_retry',self.c,create=True),patch.object(service.M,'audit',lambda *a,**kw:None)]:p.start();self.addCleanup(p.stop)
 async def test_same_run_only_readonly_permit_replays_real_chain(self):
  state=self.repo.state();task=next(t for t in state['tasks'] if t['id']==self.f.b['task_id']);p=self.c.sent_image_recovery_proof(state,task,storage_root=self.f.root)
  old=copy.deepcopy(next(r for r in state['runs'] if r['id']==p['run_id']));immutable={Path(k):Path(k).read_bytes() for k in (p['preflight_resume']['permit_path'],p['preflight_resume']['claim_path'],p['guard_resume']['permit_path'],p['guard_resume']['claim_path'],str(self.f.intent))}
  out=await self.s._queue_explicit_bg10_image_recovery(p['task_id'],{'image_recovery_key':p['key'],'run_id':p['run_id'],'action':'RECOVER_EXPLICIT_BG10_IMAGE','stage':'background'})
  final=self.repo.state();task=next(t for t in final['tasks'] if t['id']==p['task_id']);record=task['context']['production']['explicit_background_retry'];rec=record['image_recovery']
  self.assertTrue(out['accepted']);self.assertEqual(rec['old_run_snapshot'],old);self.assertEqual(rec['status'],'PENDING');self.assertEqual(record['status'],'PENDING_IMAGE_RECOVERY')
  self.assertEqual(self.c.validate_image_recovery(p['request_path'],p['binding'],expected_recovery=rec,require_pending=True,require_unrecovered=True)['key'],p['key'])
  self.assertTrue(self.c.validate_image_recovery_state(final,task,p['binding'],self.f.root))
  for path,data in immutable.items():self.assertEqual(path.read_bytes(),data)
  self.assertEqual(next(r for r in final['runs'] if r['id']==p['run_id'])['status'],'queued')
