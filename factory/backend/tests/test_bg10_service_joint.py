"""Joint local-only fake SDK and real evidence replay, no provider calls."""
import asyncio,copy,hashlib,importlib.util,json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import unittest
from test_runtime_adoption_canonical import CanonicalRuntimeAdoptionTests
from test_approved_background_retry_handler import RetryHandlerTests,H,load
from app.integrations import factory_shadowbot_chatgpt as olddesktop
from app.integrations import existing_background_adoption as oldproof
from test_explicit_bg10_service import module as service_module,MemoryRepo

C=load('explicit_background_retry');R=load('shadowbot_runtime_repair')
def sha(p):return hashlib.sha256(Path(p).read_bytes()).hexdigest()
def write(p,obj):p.parent.mkdir(parents=True,exist_ok=True);p.write_text(json.dumps(obj,ensure_ascii=False))

class JointTests(unittest.TestCase):
 def setUp(self):
  self.old=CanonicalRuntimeAdoptionTests('runTest');self.old.setUp();self.addCleanup(self.old.doCleanups)
  self.f=self.old.f;self.root=self.old.root;self.state=self.old.state;self.task=self.old.task;self.bg=self.f.binding
  self.sdk=RetryHandlerTests('runTest');self.sdk.setUp();self.addCleanup(self.sdk.doCleanups)
  for p in (patch.object(H,'FACTORY_ROOT',self.root),patch.object(H,'_explicit_retry_contract',return_value=C),
            patch.object(R,'_explicit_retry_desktop',return_value=H)):
   p.start();self.addCleanup(p.stop)
  self.reseal_bg09_with_real_media()
  self.make_bg10()
 def reseal_bg09_with_real_media(self):
  media=self.root/'test-media';media.mkdir()
  paths={}
  for name in ('source','person','alpha','manifest','first','first_bg'):
   p=media/(name+'.bin');p.write_bytes(('synthetic-'+name).encode());paths[name]=p
  person,source,first,firstbg,_=self.state['assets'];b=self.bg;p=self.task['context']['production']
  b.update(source_sha256=sha(paths['source']),rgb_sha256=sha(paths['person']),alpha_sha256=sha(paths['alpha']),manifest_sha256=sha(paths['manifest']))
  source.update(storage_path=str(paths['source']),sha256=b['source_sha256'])
  person.update(storage_path=str(paths['person']),sha256=b['rgb_sha256'])
  person['legacy_reference'].update(source_sha256=b['source_sha256'],alpha_sha256=b['alpha_sha256'],manifest_sha256=b['manifest_sha256'],alpha_path=str(paths['alpha']),manifest_path=str(paths['manifest']))
  first.update(storage_path=str(paths['first']),sha256=sha(paths['first']))
  firstbg.update(storage_path=str(paths['first_bg']),sha256=sha(paths['first_bg']))
  item=self.task['context']['person_serial_queues'][0]['items'][0];item.update({k:b[k] for k in ('source_sha256','rgb_sha256','alpha_sha256')})
  self.task['context']['person_serial_queues'][0].update(status='ACTIVE',cursor=0,last_error={'code':'UNKNOWN_EXTERNAL_RESULT','message':'UNKNOWN_EXTERNAL_RESULT：存在未确认外部结果，保留回执并停止'})
  p['manual_person_review'].update(person_sha256=b['rgb_sha256'],alpha_sha256=b['alpha_sha256'],manifest_sha256=b['manifest_sha256'],source_sha256=b['source_sha256'])
  p['first_composition'].update(source_sha256=b['source_sha256'],rgb_sha256=b['rgb_sha256'],alpha_sha256=b['alpha_sha256'],composition_sha256=first['sha256'],background_sha256=firstbg['sha256'])
  # Rebuild the independently saved BG09 request/permit/claim after changing synthetic media IDs.
  req=json.loads(self.f.req_path.read_text());req['binding']=b;write(self.f.req_path,req)
  permit=json.loads(self.f.permit_path.read_text());permit.update(binding=b,request_sha256=sha(self.f.req_path));write(self.f.permit_path,permit)
  claim=json.loads(self.f.claim.read_text());claim.update(request_sha256=sha(self.f.req_path),permit_sha256=sha(self.f.permit_path));write(self.f.claim,claim)
  out=json.loads(self.old.response.read_text());out.update(request_sha256=sha(self.f.req_path),permit_sha256=sha(self.f.permit_path),claim_sha256=sha(self.f.claim));write(self.old.response,out)
  validation=oldproof.validate_adoption(b,self.old.original,out,self.f.image)
  resolution=p['existing_background_adoption']['resolution'];resolution.update(adoption_key=validation['adoption_key'],response_sha256=sha(self.old.response))
  ref=self.state['assets'][-1]['legacy_reference']['manual_external_retry'];ref.update(adoption_key=validation['adoption_key'],response_sha256=resolution['response_sha256'])
  assert oldproof.reconciled_existing_background(self.state,self.task,storage_root=self.root)
 def make_bg10(self):
  text='unit synthetic BG10 prompt';chat=self.bg['conversation_url'];appid='unit-app';identity=hashlib.sha256(json.dumps({'instruction':text,'app_id':appid},ensure_ascii=False,sort_keys=True).encode()).hexdigest()
  for attr,value in {'TASK':'task-1','PROMPT':'prompt-10','ORIGINAL_RUN':'old-bg10','ORIGINAL_EXEC':'6'*32,'INSTRUCTION_SHA':hashlib.sha256(text.encode()).hexdigest(),'ORIGINAL_IDENTITY':identity,'CHAT':chat}.items():
   p=patch.object(C,attr,value);p.start();self.addCleanup(p.stop)
  d=self.root/'rpa/backgrounds/task-1/25da467d3069fcf354ca4ef2598b9e8028b823e57a80005e6a410d66635aeb4e/BG10';d.mkdir(parents=True)
  queue=self.root/'rpa/rpa_queue';exe=C.ORIGINAL_EXEC;turn='5f6d6fda-732c-4bc2-8283-7270e308a217'
  files={'request':d/'background_image_request.json','ack':d/'rpa_submit_receipt.json','checkpoint':d/'rpa_presubmit_checkpoint.json','ui':d/'rpa_ui_state.json',
   'ticket':queue/(exe+'.json'),'claim':queue/(exe+'.claim.json'),'download_claim':queue/(exe+'.download-recovery.claim.json'),
   'version_claim':queue/(exe+'.download-recovery-907b78c51b2f.claim.json'),'response':d/'rpa_response.json',
   'archived_response':d/'rpa_response_download_recovery_483c64d578746dc1.json',
   'initial_diagnostic':d/'rpa_dom_diagnostic_1793792515841696000.json','diagnostic':d/'rpa_dom_diagnostic_1793802066435834000.json'}
  core={'identity':identity,'execution_id':exe};req={**core,'action':'generate','instruction':text,'chatgpt_url':chat,'download_dir':str(d),'response_path':str(d/'rpa_response.json')}
  write(files['request'],req);write(d/'background_image.json',{**req,'app_id':appid});write(files['ack'],{**core,'status':'acknowledged','prompt_turn_key':turn,'baseline_turn_keys':['pre'],'conversation_url':chat})
  write(files['checkpoint'],{**core,'status':'verified_not_submitted','turn_keys':['pre'],'instruction_count':0,'url':chat});write(files['ui'],{'identity':identity,'status':'submitted','conversation_url':chat})
  for k in ('ticket','claim','download_claim','version_claim'):write(files[k],{**core,'request_path':str(files['request']),**({'action':'resume_download_only','paid_requests':0} if k in {'download_claim','version_claim'} else {}),**({'handler_fingerprint':'907b78c51b2f'} if k=='version_claim' else {})})
  write(files['response'],{**core,'status':'failed'});write(files['archived_response'],{**core,'status':'failed'});write(files['initial_diagnostic'],{'status':'unit'});write(files['diagnostic'],{'status':'unit'})
  ledger=json.loads(self.f.ledger.read_text());old_entry={'family':'background','request_key':'task-1:key:BG10','status':'RESERVED','reserved_at':'2030-01-01T01:00:00+00:00'};ledger['requests'].append(old_entry);write(self.f.ledger,ledger)
  b={'task_id':'task-1','prompt_id':'prompt-10','original_run_id':'old-bg10','original_execution_id':exe,'original_identity':identity,
   'original_prompt_turn_key':turn,'instruction_sha256':C.INSTRUCTION_SHA,'conversation_url':chat,'batch_id':'batch','queue_id':'queue','cursor':0,
   'source_asset_id':'source','source_sha256':self.bg['source_sha256'],'person_asset_id':'person','rgb_sha256':self.bg['rgb_sha256'],
   'alpha_sha256':self.bg['alpha_sha256'],'manifest_sha256':self.bg['manifest_sha256'],'manual_review_id':'human-review','first_review_id':'first-review',
   'watermark_review_id':'wm','watermark_fingerprint':'f'*64,'original_reservation_authorization_id':'auth','original_reservation_key':old_entry['request_key'],
   'original_reservation_entry_sha256':C.digest(old_entry),'original_request_path':str(files['request']),'original_files':{k:str(v) for k,v in files.items()},
   **{('original_'+k+'_sha256'):sha(v) for k,v in files.items()}}
  b['once_key']=C.once_key(b);b.update(consent_id='consent',new_execution_id='7'*32,new_run_id='new-run',new_identity=identity,
   new_reservation_key='task-1:approved-bg10-retry:'+b['once_key'],new_reservation_authorization_id='auth')
  directory=self.root/'rpa/approved_background_retries/task-1'/b['once_key']/b['new_execution_id'];directory.mkdir(parents=True)
  b['new_request_path']=str(directory/'background_image_request.json');snapshot=directory/'original-ledger-snapshot.json';snapshot.write_bytes(self.f.ledger.read_bytes());b['original_ledger_snapshot_path']=str(snapshot);b['original_ledger_snapshot_sha256']=sha(snapshot)
  new_entry={'family':'background','request_key':b['new_reservation_key'],'status':'RESERVED','reserved_at':'2030-01-01T02:00:00+00:00'};b['new_reservation_entry_sha256']=C.digest(new_entry);ledger['requests'].append(new_entry);write(self.f.ledger,ledger)
  write(self.root/'external_budget/active.json',{'id':'auth','status':'APPROVED','limits':{'background':None},'limit_policy':'UNLIMITED_USER_AUTHORIZED','task_ids':['task-1']})
  self.b=b;self.task.update(status='WAITING_MANUAL',current_stage='background',project_id='project',source_video_id='video',country='US',keyword='unit',collector_result={})
  self.task['context']['source_watermark_reviews']=[{'review_id':'wm','asset_id':'source','status':'approved','fingerprint':'f'*64,'confirmed_full_video_watermark_free':True}]
  self.state['reviews'].append({'id':'wm','task_id':'task-1','asset_id':'source','status':'approved','issues':['WATERMARK_UNVERIFIED']})
  p=self.task['context']['production'];p['waiting']={'reason':'UNKNOWN_EXTERNAL_REQUEST','prompt_id':'prompt-10'};p['explicit_background_retry']={'status':'PENDING_SUBMISSION','authority':'EXPLICIT_USER_CHOICE','consent_id':'consent','binding':b,'policy':C.POLICY,'scope':'BG10_SAME_PROMPT_NEW_REQUEST_DUPLICATE_RISK_ACCEPTED','user_message':'允许 BG10 重新提交一次','basis':{k:b[k] for k in C.KEYS}}
  self.state['prompts'].append({'id':'prompt-10','task_id':'task-1','status':'READY','ordinal':10})
  self.state['runs'] += [{'id':'old-bg10','task_id':'task-1','stage':'background','provider':'BackgroundRPAAdapter','status':'waiting_review','error_code':'UNKNOWN_EXTERNAL_REQUEST'},
    {'id':'new-run','task_id':'task-1','stage':'background','provider':'BackgroundRPAAdapter','status':'queued','resource_info':{'explicit_background_retry':{'once_key':b['once_key'],'execution_id':b['new_execution_id']}}}]
  self.state['batches'][0].update(status='COMPLETED_WITH_ERRORS',active_task_id=None);self.state['batches'][0]['items'][0].update(status='WAITING_MANUAL',stage='background')
  self.sdk.queue=self.f.queue.resolve();self.sdk.rpa=self.f.rpa.resolve();self.sdk.binding=b;self.sdk.execution=b['new_execution_id'];self.sdk.once=b['once_key'];self.sdk.identity=identity;self.sdk.directory=directory;self.sdk.path=directory/'background_image_request.json';self.sdk.permit=directory/'approved_background_retry_permit.json'
  self.sdk.request=H.build_approved_background_retry_request(b,text,directory);write(self.sdk.path,self.sdk.request)
  common={k:self.sdk.request[k] for k in ('action','identity','execution_id','once_key','consent_id','task_id','prompt_id')}
  write(self.sdk.permit,{'schema':'factory.approved-background-retry-permit.v1',**common,'binding':b,'request_sha256':sha(self.sdk.path),'max_submissions':1,
   **{k:b[k] for k in ('new_reservation_key','new_reservation_authorization_id','new_reservation_entry_sha256')}})
  self.sdk.draft=text;self.sdk.page.get_url.return_value=chat;self.sdk.baseline.update(url=chat,matches=[{'turn_key':'old-ack','prompt_exact_count':1,'instruction_normalized':text}]);self.sdk.before.update(url=chat,instruction_normalized=text)
  # Use the local fake page only. The shared contracts are real, not stubbed.
  self.sdk.claim();self.assertTrue(C.validate_retry_state(self.state,self.task,b,self.root));C.validate_retry_permission(self.sdk.path,self.sdk.permit,b)
  self.response=H.run_approved_background_retry(self.sdk.path);self.assertEqual(self.response['status'],'READY',self.response.get('error'))
  self.verified=C.validate_retry_result(b,self.response,self.response['image']);self.assertEqual(self.verified['status'],'VALIDATED')
 def test_pending_to_consumed_canonical_and_future_ledger_append(self):
  # Assemble exactly the result the real asset registry records.
  b=self.b;r=self.response;image_path=r['image'];response_path=Path(b['new_request_path']).parent/'rpa_response.json'
  provenance={k:b[k] for k in ('consent_id','once_key','original_run_id','original_execution_id','new_run_id','new_execution_id')}
  provenance.update(result_key=self.verified['result_key'],response_path=str(response_path),response_sha256=sha(response_path))
  self.state['assets'].append({'id':'bg10-new','task_id':'task-1','type':'background','status':'READY','registry_status':'registered',
   'storage_path':image_path,'source_system':'FACTORY_EXPLICIT_BG_RETRY','sha256':self.verified['image_sha256'],
   'legacy_reference':{'factory_fingerprint':'8'*64,'processing_run_id':'new-run','prompt_id':'prompt-10','explicit_background_retry':provenance}})
  resolution={'schema':'factory.explicit-background-retry-resolution.v1',**provenance,'new_identity':b['new_identity'],
   'image_asset_id':'bg10-new','image_sha256':self.verified['image_sha256'],'new_ack_turn_key':self.verified['new_ack_turn_key'],'validated_at':'2030-01-01T03:00:00Z'}
  self.state['runs'][-1].update(status='success',exit_code=0);self.task['context']['production']['explicit_background_retry'].update(status='CONSUMED',resolution=resolution)
  result=C.reconciled_explicit_background_retry(self.state,self.task,storage_root=self.root,verify_media=True)
  self.assertIsNotNone(result);self.assertEqual(result['original_run_id'],'old-bg10')
  ledger=json.loads(self.f.ledger.read_text());ledger['requests'].append({'family':'background','request_key':'task-1:BG11','status':'RESERVED','reserved_at':'2030-01-01T04:00:00+00:00'});write(self.f.ledger,ledger)
  self.assertIsNotNone(C.reconciled_explicit_background_retry(self.state,self.task,storage_root=self.root))
  ledger['requests'][1]['status']='FAILED';write(self.f.ledger,ledger)
  self.assertIsNone(C.reconciled_explicit_background_retry(self.state,self.task,storage_root=self.root))
 def test_real_watcher_registers_and_reuses_bg10_asset(self):
  import sys,app.integrations
  repo=MemoryRepo(self.state)
  s=service_module.ProductionService.__new__(service_module.ProductionService)
  s.repository=repo;s.settings=SimpleNamespace(storage_root=self.root,legacy_video_auto_root=self.root/'video_auto');s.start_lock=asyncio.Lock()
  def register(task,evidence,kind,run_id,**kwargs):
   a={'id':'bg10-new','task_id':'task-1','type':'background','status':'READY','registry_status':'registered',
      'storage_path':evidence['path'],'sha256':evidence['sha256'],'source_system':evidence['source_system'],
      'legacy_reference':{**evidence['legacy_reference'],'processing_run_id':run_id,'prompt_id':kwargs['prompt_id']}}
   repo.s['assets'].append(a);return copy.deepcopy(a)
  s.registry=SimpleNamespace(register=register)
  launched=[]
  async def launch(batch_id):launched.append(batch_id)
  s.launch=launch
  with patch.dict(sys.modules,{'app.integrations.explicit_background_retry':C}), \
       patch.object(app.integrations,'explicit_background_retry',C,create=True), \
       patch.object(service_module,'unresolved_business_tickets',return_value=None), \
       patch.object(service_module,'audit',lambda *a,**kw:None):
   # Only the queue inventory adapter is stubbed; both independent old/new
   # evidence chains, media decoding and both canonical functions are real.
   asyncio.run(s._observe_explicit_bg10_retry(repo.state()))
   saved=repo.s['tasks'][0]['context']['production']['explicit_background_retry']
   self.assertEqual(saved['status'],'CONSUMED');self.assertEqual(repo.s['batches'][0]['status'],'QUEUED')
   self.assertEqual(launched,['batch']);self.assertEqual(repo.s['runs'][-2]['error_code'],'UNKNOWN_EXTERNAL_REQUEST')
   self.assertEqual(repo.s['runs'][-1]['status'],'success')
   self.assertIsNotNone(C.reconciled_explicit_background_retry(repo.s,repo.s['tasks'][0],storage_root=self.root,verify_media=True))
   selected=s._asset('task-1','background','prompt-10');self.assertEqual(selected['id'],'bg10-new')
   self.assertFalse(service_module._serial_unknown_run_blocks(repo.s,'task-1',self.root))
   repo.s['runs'].append({'id':'other','task_id':'task-1','stage':'background','provider':'BackgroundRPAAdapter','status':'waiting_review','error_code':'UNKNOWN_EXTERNAL_REQUEST'})
   self.assertTrue(service_module._serial_unknown_run_blocks(repo.s,'task-1',self.root))
 def test_real_sqlite_runtime_guard_and_watcher(self):
  import sys,app.integrations
  # Model committed snapshots in an actual isolated SQLite database.
  parent=self
  class SQLiteMirrorRepo(MemoryRepo):
   def persist(self):parent.old.state=self.s;parent.old.persist()
   def mutate(self,fn):
    out=super().mutate(fn);self.persist();return out
  repo=SQLiteMirrorRepo(copy.deepcopy(self.state));repo.persist()
  s=service_module.ProductionService.__new__(service_module.ProductionService)
  s.repository=repo;s.settings=SimpleNamespace(storage_root=self.root,legacy_video_auto_root=self.root/'video_auto');s.start_lock=asyncio.Lock()
  def register(task,evidence,kind,run_id,**kwargs):
   a={'id':'bg10-new','task_id':'task-1','type':'background','status':'READY','registry_status':'registered',
      'storage_path':evidence['path'],'sha256':evidence['sha256'],'source_system':evidence['source_system'],
      'legacy_reference':{**evidence['legacy_reference'],'processing_run_id':run_id,'prompt_id':kwargs['prompt_id']}}
   repo.s['assets'].append(a);repo.persist();return copy.deepcopy(a)
  s.registry=SimpleNamespace(register=register);launched=[]
  async def launch(batch_id):launched.append(batch_id)
  s.launch=launch
  H2=load('factory_shadowbot_chatgpt')
  with patch.dict(sys.modules,{'app.integrations.explicit_background_retry':C}), \
       patch.object(app.integrations,'explicit_background_retry',C,create=True), \
       patch.object(H2,'FACTORY_ROOT',self.root),patch.object(H2,'_explicit_retry_contract',return_value=C), \
       patch.object(H,'_approved_background_retry_permission',side_effect=H2._approved_background_retry_permission), \
       patch.object(service_module,'unresolved_business_tickets',side_effect=R.unresolved_business_tickets), \
       patch.object(service_module,'audit',lambda *a,**kw:None):
   self.assertIsNone(R.unresolved_business_tickets(self.root,allowed_explicit_retry={'binding':self.b}))
   asyncio.run(s._observe_explicit_bg10_retry(repo.state()))
   saved=repo.s['tasks'][0]['context']['production']['explicit_background_retry']
   self.assertEqual(saved['status'],'CONSUMED');self.assertEqual(launched,['batch'])
   self.assertIsNotNone(C.reconciled_explicit_background_retry(repo.s,repo.s['tasks'][0],storage_root=self.root,verify_media=True))
   self.assertIsNone(R.unresolved_business_tickets(self.root))
   ledger=json.loads(self.f.ledger.read_text());ledger['requests'].append({'family':'background',
       'request_key':'task-1:BG11','status':'RESERVED','reserved_at':'2030-01-01T04:00:00+00:00'})
   write(self.f.ledger,ledger);self.assertIsNone(R.unresolved_business_tickets(self.root))
   ledger['requests'][1]['status']='FAILED';write(self.f.ledger,ledger)
   self.assertIsNotNone(R.unresolved_business_tickets(self.root))
 def test_unscoped_serial_unknown_never_hides_pending_ai_quality(self):
  import sys,app.integrations
  self.task['context']['production']['ai_composition_checks']=[{'status':'UNKNOWN'}]
  repo=MemoryRepo(self.state);s=service_module.ProductionService.__new__(service_module.ProductionService)
  s.repository=repo;s.settings=SimpleNamespace(storage_root=self.root,legacy_video_auto_root=self.root/'video_auto');s.start_lock=asyncio.Lock()
  def register(task,evidence,kind,run_id,**kwargs):
   a={'id':'bg10-new','task_id':'task-1','type':'background','status':'READY','registry_status':'registered',
      'storage_path':evidence['path'],'sha256':evidence['sha256'],'source_system':evidence['source_system'],
      'legacy_reference':{**evidence['legacy_reference'],'processing_run_id':run_id,'prompt_id':kwargs['prompt_id']}}
   repo.s['assets'].append(a);return copy.deepcopy(a)
  s.registry=SimpleNamespace(register=register)
  with patch.dict(sys.modules,{'app.integrations.explicit_background_retry':C}), \
       patch.object(app.integrations,'explicit_background_retry',C,create=True), \
       patch.object(service_module,'unresolved_business_tickets',return_value=None), \
       patch.object(service_module,'audit',lambda *a,**kw:None):
   for status in ('STARTED','UNKNOWN','unknown'):
    repo.s['tasks'][0]['context']['production']['ai_composition_checks'][0]['status']=status
    with self.subTest(status=status),self.assertRaisesRegex(ValueError,'EXPLICIT_RETRY_AI_RESULT_UNCONFIRMED'):
     C.validate_retry_state(repo.s,repo.s['tasks'][0],self.b,self.root)
   with self.assertRaisesRegex(ValueError,'EXPLICIT_RETRY_AI_RESULT_UNCONFIRMED'):
    asyncio.run(s._complete_explicit_bg10_retry('task-1'))
   self.assertEqual(repo.s['batches'][0]['status'],'COMPLETED_WITH_ERRORS')
   self.assertEqual(repo.s['runs'][-1]['status'],'queued')
   repo.s['tasks'][0]['context']['person_serial_queues'][0]['last_error']['prompt_id']='prompt-10'
   with self.assertRaisesRegex(ValueError,'EXPLICIT_RETRY_AI_RESULT_UNCONFIRMED'):
    asyncio.run(s._complete_explicit_bg10_retry('task-1'))
   self.assertEqual(repo.s['batches'][0]['status'],'COMPLETED_WITH_ERRORS')
 def test_sender_rechecks_fifo_person_source_and_watermark_changes(self):
  cases=(
   lambda s:s['tasks'][0]['context']['person_serial_queues'][0]['items'][0].update(alpha_sha256='0'*64),
   lambda s:s['tasks'][0]['context']['person_serial_queues'][0]['items'][0].update(source_asset_id='foreign'),
   lambda s:s['tasks'][0]['context']['person_serial_queues'][0]['items'][0].update(manual_review_id='foreign'),
   lambda s:s['tasks'][0]['context']['production']['manual_person_review'].update(person_sha256='0'*64),
   lambda s:s['assets'].append({'id':'new-source','task_id':'task-1','type':'source','status':'READY','registry_status':'registered','sha256':'0'*64,'legacy_reference':{}}),
   lambda s:s['tasks'][0]['context']['source_watermark_reviews'].append({'review_id':'pending-wm','asset_id':'source','status':'pending'}),
  )
  for index,change in enumerate(cases):
   state=copy.deepcopy(self.state);change(state)
   with self.subTest(index=index),self.assertRaises(ValueError):C.validate_retry_state(state,state['tasks'][0],self.b,self.root)
