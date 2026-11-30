"""Isolated SQLite + service + real queue scanner + full receipt replay."""
import asyncio,copy,inspect,textwrap,unittest
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path
import test_bg10_service_joint as joint
import test_bg10_guard_resume_service as service
import test_guard_resume_proof as pf

class SQLiteJoint(unittest.IsolatedAsyncioTestCase):
 async def asyncSetUp(self):
  source=textwrap.dedent(inspect.getsource(joint.JointTests.make_bg10))
  source=source.replace("write(files['response'],{**core,'status':'failed'});write(files['archived_response'],{**core,'status':'failed'})", "write(files['response'],{**core,'status':'failed','recovery':'download_only','paid_requests':0,'error':'FACTORY_RPA_IMAGE_IDENTITY_UNCONFIRMED: not found'});write(files['archived_response'],{**core,'status':'failed','error':'chatgpt_image_timeout'});write(d/('rpa_response_'+exe+'_download_control_failed.json'),{**core,'status':'failed','error':'chatgpt_image_timeout'})")
  source=source.replace("'request_key':'task-1:key:BG10'", "'request_key':'task-1:25da467d3069fcf354ca4ef2598b9e8028b823e57a80005e6a410d66635aeb4e:BG10'")
  exec(source,joint.__dict__);p=patch.object(joint.JointTests,'make_bg10',joint.__dict__['make_bg10']);p.start();self.addCleanup(p.stop)
  self.f=pf.GuardProofTests('runTest');self.f.setUp();self.addCleanup(self.f.doCleanups)
  self.c=pf.C;self.j=self.f.old.j;self.runtime=joint.load('shadowbot_runtime_repair');self.handler=joint.load('factory_shadowbot_chatgpt');self.desktop=joint.olddesktop
  parent=self
  class SQLiteMirrorRepo(service.Repo):
   def persist(self):parent.j.old.state=self.s;parent.j.old.persist()
   def mutate(self,fn):
    out=super().mutate(fn);self.persist();return out
  self.repo=SQLiteMirrorRepo(self.f.state);self.repo.persist()
  self.s=service.M.ProductionService.__new__(service.M.ProductionService);self.s.repository=self.repo;self.s.settings=SimpleNamespace(storage_root=self.j.root);self.s.start_lock=asyncio.Lock()
  self.s._existing_background_consumer_ready=lambda:True
  def exact_old(settings,state,task,run):
   b=task['context']['production']['explicit_background_retry']['binding'];p=Path(b['original_request_path']);request=__import__('json').loads(p.read_text())
   return self.desktop.late_submitted_download_proof(p,request)
  import sys
  patches=[patch.dict(sys.modules,{'app.integrations.explicit_background_retry':self.c}),patch('app.integrations.explicit_background_retry',self.c,create=True),patch.object(service.M,'audit',lambda *a,**k:None),patch.object(service.M,'bound_download_proof',side_effect=exact_old),patch.object(service.M,'unresolved_business_tickets',side_effect=self.runtime.unresolved_business_tickets),patch.object(self.handler,'FACTORY_ROOT',self.j.root),patch.object(self.handler,'_explicit_retry_contract',return_value=self.c),patch.object(self.runtime,'_explicit_retry_desktop',return_value=self.handler)]
  for p in patches:p.start();self.addCleanup(p.stop)
  self.proof=self.c.guard_failure_evidence(self.repo.state(),self.repo.s['tasks'][0],self.j.root)
 async def test_full_service_real_scanner_and_db_uses_existing_run(self):
  old_runs=copy.deepcopy(self.repo.s['runs']);ledger=self.j.f.ledger.read_bytes();queue=sorted(x.name for x in self.j.f.queue.iterdir())
  p=self.proof;kept={Path(p[k]):Path(p[k]).read_bytes() for k in ('prior_permit_path','prior_claim_path','prior_failed_response_path')}
  out=await self.s._resume_explicit_bg10_guard(p['task_id'],{'guard_key':p['key'],'run_id':p['run_id']})
  self.assertTrue(out['accepted']);self.assertEqual(out['run_id'],p['run_id']);self.assertEqual(out['execution_id'],p['execution_id'])
  self.assertEqual(self.j.f.ledger.read_bytes(),ledger);self.assertEqual(sorted(x.name for x in self.j.f.queue.iterdir()),queue);self.assertEqual(len(self.repo.s['runs']),len(old_runs))
  record=self.repo.s['tasks'][0]['context']['production']['explicit_background_retry'];self.assertEqual(record['status'],'PENDING_SUBMISSION');self.assertEqual(record['guard_resume']['status'],'PENDING')
  self.assertEqual(record['guard_resume']['old_run_snapshot'],next(x for x in old_runs if x['id']==p['run_id']))
  for path,raw in kept.items():self.assertEqual(path.read_bytes(),raw)
  self.assertFalse((self.j.root/'rpa/approved_background_retry_claims'/(p['once_key']+'.guard-resume.claim.json')).exists())
  self.assertEqual(self.c.validate_guard_resume(p['request_path'],p['binding'],expected_guard=record['guard_resume'],require_pending=True,require_unsubmitted=True)['key'],p['key'])
 async def test_other_unknown_ticket_prevents_publish(self):
  import json
  p=self.proof;exe='e'*32;d=self.j.root/'rpa/backgrounds/another/abc/BG11';d.mkdir(parents=True);path=d/'background_image_request.json'
  req={'execution_id':exe,'identity':'a'*64,'action':'generate'};path.write_text(json.dumps(req));(self.j.f.queue/(exe+'.json')).write_text(json.dumps({**req,'request_path':str(path)}))
  with self.assertRaises(service.M.HTTPException):await self.s._resume_explicit_bg10_guard(p['task_id'],{'guard_key':p['key'],'run_id':p['run_id']})
  self.assertFalse((Path(p['request_path']).parent/'guard_resume_permit.json').exists());self.assertTrue(Path(p['original_response_path']).is_file())
