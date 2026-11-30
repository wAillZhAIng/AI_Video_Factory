"""Isolated SQLite + service + real queue scanner + full receipt replay."""
import asyncio,copy,inspect,textwrap,unittest
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path
import test_bg10_service_joint as joint
import test_bg10_image_recovery_service as service
import test_sent_image_proof as pf

class SQLiteJoint(unittest.IsolatedAsyncioTestCase):
 async def asyncSetUp(self):
  source=textwrap.dedent(inspect.getsource(joint.JointTests.make_bg10))
  source=source.replace("write(files['response'],{**core,'status':'failed'});write(files['archived_response'],{**core,'status':'failed'})", "write(files['response'],{**core,'status':'failed','recovery':'download_only','paid_requests':0,'error':'FACTORY_RPA_IMAGE_IDENTITY_UNCONFIRMED: not found'});write(files['archived_response'],{**core,'status':'failed','error':'chatgpt_image_timeout'});write(d/('rpa_response_'+exe+'_download_control_failed.json'),{**core,'status':'failed','error':'chatgpt_image_timeout'})")
  source=source.replace("'request_key':'task-1:key:BG10'", "'request_key':'task-1:25da467d3069fcf354ca4ef2598b9e8028b823e57a80005e6a410d66635aeb4e:BG10'")
  exec(source,joint.__dict__);p=patch.object(joint.JointTests,'make_bg10',joint.__dict__['make_bg10']);p.start();self.addCleanup(p.stop)
  self.f=pf.SentImageProofTests('runTest');self.f.setUp();self.addCleanup(self.f.doCleanups)
  self.c=pf.C;self.j=self.f.old.old.j;self.runtime=joint.load('shadowbot_runtime_repair');self.handler=joint.load('factory_shadowbot_chatgpt');self.desktop=joint.olddesktop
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
  self.proof=self.c.sent_image_recovery_proof(self.repo.state(),self.repo.s['tasks'][0],storage_root=self.j.root)
 async def test_full_service_real_scanner_and_db_uses_existing_run(self):
  old_runs=copy.deepcopy(self.repo.s['runs']);ledger=self.j.f.ledger.read_bytes();queue=sorted(x.name for x in self.j.f.queue.iterdir())
  p=self.proof;kept={Path(group[k]):Path(group[k]).read_bytes() for group in (p['preflight_resume'],p['guard_resume']) for k in ('permit_path','claim_path','failed_response_path')}
  out=await self.s._queue_explicit_bg10_image_recovery(p['task_id'],{'image_recovery_key':p['key'],'run_id':p['run_id']})
  self.assertTrue(out['accepted']);self.assertEqual(out['run_id'],p['run_id']);self.assertEqual(out['execution_id'],p['execution_id'])
  self.assertEqual(self.j.f.ledger.read_bytes(),ledger);self.assertEqual(sorted(x.name for x in self.j.f.queue.iterdir()),queue);self.assertEqual(len(self.repo.s['runs']),len(old_runs))
  record=self.repo.s['tasks'][0]['context']['production']['explicit_background_retry'];self.assertEqual(record['status'],'PENDING_IMAGE_RECOVERY');self.assertEqual(record['image_recovery']['status'],'PENDING')
  self.assertEqual(record['image_recovery']['old_run_snapshot'],next(x for x in old_runs if x['id']==p['run_id']))
  for path,raw in kept.items():self.assertEqual(path.read_bytes(),raw)
  self.assertFalse((self.j.root/'rpa/approved_background_retry_claims'/(p['once_key']+'.image-recovery.claim.json')).exists())
  self.assertEqual(self.c.validate_image_recovery(p['request_path'],p['binding'],expected_recovery=record['image_recovery'],require_pending=True,require_unrecovered=True)['key'],p['key'])
 async def test_other_unknown_ticket_prevents_publish(self):
  import json
  p=self.proof;exe='e'*32;d=self.j.root/'rpa/backgrounds/another/abc/BG11';d.mkdir(parents=True);path=d/'background_image_request.json'
  req={'execution_id':exe,'identity':'a'*64,'action':'generate'};path.write_text(json.dumps(req));(self.j.f.queue/(exe+'.json')).write_text(json.dumps({**req,'request_path':str(path)}))
  with self.assertRaises(service.M.HTTPException):await self.s._queue_explicit_bg10_image_recovery(p['task_id'],{'image_recovery_key':p['key'],'run_id':p['run_id']})
  self.assertFalse((Path(p['request_path']).parent/'image_recovery_permit.json').exists());self.assertTrue(Path(p['original_response_path']).is_file())
 async def test_fake_sdk_only_readonly_ready_registers_and_resumes_same_batch(self):
  import base64,hashlib,io,json,sys
  from unittest.mock import Mock
  import zlib,struct
  p=self.proof;out=await self.s._queue_explicit_bg10_image_recovery(p['task_id'],{'image_recovery_key':p['key'],'run_id':p['run_id'],'action':'RECOVER_EXPLICIT_BG10_IMAGE','stage':'background'})
  self.assertTrue(out['accepted']);h=self.handler;request=json.loads(Path(p['request_path']).read_text());b=p['binding'];url=b['conversation_url']
  wanted=' '.join(request['instruction'].split());key='new-observed-turn'
  history={'url':url,'turn_keys':['anchor',key],'duplicate_turn_keys':False,'matches':[{'turn_key':key,'prompt_exact_count':1,'instruction_normalized':wanted}]}
  before={'status':'READY','url':url,'turn_key':key,'new_ack_turn_key':key,'container_count':1,'prompt_exact_count':1,'instruction_normalized':wanted,'source_scope':'SAME_EXPLICIT_NEW_TURN_PAIR','author_role':'UNVERIFIED','image_count':1,'candidate_count':1,'image_complete':True,'src':'blob:one','width':512,'height':768}
  def chunk(k,d):return struct.pack('>I',len(d))+k+d+struct.pack('>I',zlib.crc32(k+d)&0xffffffff)
  png=b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',512,768,8,2,0,0,0))+chunk(b'IDAT',zlib.compress((b'\0'+bytes([20,30,40])*512)*768))+chunk(b'IEND',b'')
  page=Mock();page.get_url.return_value=url
  def js(script,**kw):
   if script=='UNIT_SNAPSHOT':return json.dumps({'buttons':[]})
   if script==h.PROBE_VISIBLE_ALERTS:return json.dumps([])
   if script==h.RETRY_HISTORY:return json.dumps(history)
   if script==h.RETRY_BIND_IMAGE:return json.dumps(before)
   if script==h.RETRY_EXPORT_IMAGE:return json.dumps({'status':'READY','before':before,'after':before,'data':'data:image/png;base64,'+base64.b64encode(png).decode()})
   raise AssertionError('unexpected js')
  page.execute_javascript.side_effect=js
  legacy=SimpleNamespace(SNAPSHOT='UNIT_SNAPSHOT',check_blocker=Mock(),control=Mock(),paste_instruction=Mock())
  web=SimpleNamespace(get=Mock(return_value=page))
  def safe(binding):
   blocked=self.runtime.unresolved_business_tickets(self.j.root,allowed_image_recovery={'binding':binding})
   if blocked:raise ValueError(blocked)
  ticket=json.loads((self.j.f.queue/(p['execution_id']+'.json')).read_text())
  with patch.object(h,'_configured_probe_conversation',return_value=True),patch.object(h,'legacy_consumer',return_value=legacy),patch.object(h,'_image_recovery_queue_safe',side_effect=safe),patch.dict(sys.modules,{'xbot':SimpleNamespace(web=web)}):
   self.assertEqual(h._claim_image_recovery(self.j.f.queue,ticket),p['request_path'])
   value=h.run_image_recovery(p['request_path'])
  self.assertEqual(value['status'],'READY',value.get('error'));self.assertEqual(value['new_external_submissions'],0)
  legacy.control.assert_not_called();legacy.paste_instruction.assert_not_called()
  self.assertEqual(self.c.validate_retry_result(b,value,value['image'])['status'],'VALIDATED')
  self.s._fingerprint=lambda *a:'8'*64
  def register(task,evidence,kind,run_id,**kwargs):
   a={'id':'bg10-readonly','task_id':task['id'],'type':kind,'status':'READY','registry_status':'registered','storage_path':evidence['path'],'sha256':evidence['sha256'],'source_system':evidence['source_system'],'legacy_reference':{**evidence['legacy_reference'],'processing_run_id':run_id,'prompt_id':kwargs['prompt_id']}}
   self.repo.s['assets'].append(a);self.repo.persist();return copy.deepcopy(a)
  self.s.registry=SimpleNamespace(register=register)
  outcome=await self.s._complete_explicit_bg10_retry(p['task_id'])
  self.assertTrue(outcome['accepted']);self.assertEqual(outcome['batch_id'],b['batch_id']);self.assertEqual(outcome['asset_id'],'bg10-readonly')
  saved=self.repo.s['tasks'][0]['context']['production']['explicit_background_retry'];self.assertEqual(saved['status'],'CONSUMED');self.assertEqual(saved['image_recovery']['status'],'CONSUMED')
  self.assertEqual(self.repo.s['batches'][0]['status'],'QUEUED');self.assertEqual(next(r for r in self.repo.s['runs'] if r['id']==b['original_run_id'])['error_code'],'UNKNOWN_EXTERNAL_REQUEST')
  self.assertIsNotNone(self.c.reconciled_explicit_background_retry(self.repo.s,self.repo.s['tasks'][0],storage_root=self.j.root,verify_media=True))
