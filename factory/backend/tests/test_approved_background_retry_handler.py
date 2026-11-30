"""UNIT_ONLY new action, real JS and fake SDK; no production/provider writes."""
import base64,hashlib,importlib.util,json,os,struct,subprocess,tempfile,unittest,zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock,patch
STAGE=Path(__file__).resolve().parents[1]/'app/integrations'
NODE='/Users/xiaoyao/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node'
def load(name):
 spec=importlib.util.spec_from_file_location('stage_'+name,STAGE/(name+'.py'));module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module
H=load('factory_shadowbot_chatgpt')
def sha(p):return hashlib.sha256(Path(p).read_bytes()).hexdigest()
class RetryHandlerTests(unittest.TestCase):
 def setUp(self):
  tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup);self.root=Path(tmp.name).resolve();self.rpa=self.root/'storage/rpa';self.queue=self.rpa/'rpa_queue';self.queue.mkdir(parents=True)
  self.execution='b'*32;self.once='c'*64;self.identity='d'*64
  self.directory=self.rpa/'approved_background_retries/task'/self.once/self.execution;self.directory.mkdir(parents=True)
  self.path=self.directory/'background_image_request.json';self.permit=self.directory/'approved_background_retry_permit.json';self.permit.write_text('{}')
  self.binding={'task_id':'task','prompt_id':'p10','original_execution_id':'a'*32,'original_run_id':'old-run','new_execution_id':self.execution,'new_run_id':'new-run','new_identity':self.identity,'consent_id':'consent','once_key':self.once,'conversation_url':'https://chatgpt.com/c/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee','instruction_sha256':hashlib.sha256(b'exact instruction').hexdigest()}
  self.request={'schema':'factory.approved-background-retry-request.v1','action':H.APPROVED_RETRY_ACTION,'identity':self.identity,'execution_id':self.execution,'task_id':'task','prompt_id':'p10','original_execution_id':'a'*32,'consent_id':'consent','once_key':self.once,'chatgpt_url':self.binding['conversation_url'],'instruction':'exact instruction','instruction_sha256':self.binding['instruction_sha256'],'download_dir':str(self.directory),'response_path':str(self.directory/'rpa_response.json'),'binding':self.binding}
  self.path.write_text(json.dumps(self.request));self.old=self.rpa/'backgrounds/task/original/BG10';self.old.mkdir(parents=True)
  (self.old/'rpa_response.json').write_bytes(b'original unknown preserved');(self.queue/('a'*32+'.download-recovery-907b78c51b2f.claim.json')).write_bytes(b'old claim immutable')
  self.old_before={p:p.read_bytes() for p in self.old.iterdir()};self.old_claim=(self.queue/('a'*32+'.download-recovery-907b78c51b2f.claim.json')).read_bytes()
  self.clicked=0;self.draft='exact instruction';self.alerts=[];self.old_available=False;self.fail_click=False;self.image_wait=False
  self.baseline={'url':self.binding['conversation_url'],'turn_keys':['old-ack'],'duplicate_turn_keys':False,'matches':[{'turn_key':'old-ack','prompt_exact_count':1,'instruction_normalized':'exact instruction'}]}
  self.before={'status':'READY','url':self.binding['conversation_url'],'turn_key':'new-ack','new_ack_turn_key':'new-ack','container_count':1,'prompt_exact_count':1,'instruction_normalized':'exact instruction','source_scope':'SAME_EXPLICIT_NEW_TURN_PAIR','author_role':'UNVERIFIED','image_count':1,'candidate_count':1,'image_complete':True,'src':'blob:new','width':512,'height':768}
  def chunk(k,d):return struct.pack('>I',len(d))+k+d+struct.pack('>I',zlib.crc32(k+d)&0xffffffff)
  self.png=b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',512,768,8,2,0,0,0))+chunk(b'IDAT',zlib.compress((b'\0'+b'\0'*1536)*768))+chunk(b'IEND',b'')
  self.button=Mock();self.button.click.side_effect=self.click
  self.legacy=SimpleNamespace(SNAPSHOT='UNIT_SNAPSHOT',check_conversation=lambda *a:None,check_blocker=lambda *a:None,
    control=Mock(return_value=self.button),paste_instruction=Mock(side_effect=lambda p,t:setattr(self,'draft',t)))
  self.page=Mock();self.page.get_url.return_value=self.binding['conversation_url'];self.page.execute_javascript.side_effect=self.js
  self.web=Mock();self.web.get.return_value=self.page
  patches=[patch.object(H,'FACTORY_ROOT',self.root),patch.object(H,'_approved_background_retry_permission',side_effect=lambda p:(Path(p).resolve(),json.loads(Path(p).read_text()),self.binding)),patch.object(H,'_approved_retry_queue_safe',return_value=True),patch.object(H,'_configured_probe_conversation',return_value=True),patch.object(H,'legacy_consumer',return_value=self.legacy),patch.dict('sys.modules',{'xbot':SimpleNamespace(web=self.web)})]
  for p in patches:p.start();self.addCleanup(p.stop)
 def click(self,**kwargs):
  self.clicked+=1
  if self.fail_click:raise RuntimeError('network result unknown')
 def js(self,script,**kwargs):
  if script=='UNIT_SNAPSHOT':return json.dumps({'editors':[{'tag':'DIV','id':'','role':'textbox','editable':'true','label':'询问 ChatGPT','input_text':self.draft}],'buttons':[]})
  if script==H.PROBE_VISIBLE_ALERTS:return json.dumps(self.alerts)
  if script==H.RETRY_HISTORY:
   if not self.clicked:return json.dumps(self.baseline)
   return json.dumps({**self.baseline,'turn_keys':['old-ack','new-ack'],'matches':self.baseline['matches']+[{'turn_key':'new-ack','prompt_exact_count':1,'instruction_normalized':' '.join(self.request['instruction'].split())}]})
  if script==H.RETRY_BIND_IMAGE:
   r=json.loads(kwargs['argument'])
   if r['expected_prompt_turn_key']=='old-ack':return json.dumps({**self.before,'turn_key':'old-ack','status':'READY' if self.old_available else 'WAITING'})
   return json.dumps(self.before)
  if script==H.RETRY_EXPORT_IMAGE:return json.dumps({'status':'READY','before':self.before,'after':self.before,'data':'data:image/png;base64,'+base64.b64encode(self.png).decode()})
  raise AssertionError('unexpected JS')
 def claim(self):
  ticket={k:self.request[k] for k in ('action','identity','execution_id','task_id','prompt_id','consent_id','once_key')};ticket['request_path']=str(self.path)
  (self.queue/(self.execution+'.json')).write_text(json.dumps(ticket));self.assertEqual(H._next_approved_background_retry(self.queue),str(self.path))
 def unchanged(self):
  self.assertEqual({p:p.read_bytes() for p in self.old.iterdir()},self.old_before)
  self.assertEqual((self.queue/('a'*32+'.download-recovery-907b78c51b2f.claim.json')).read_bytes(),self.old_claim)
 def test_exact_existing_draft_one_send_new_ack_exact_png_and_closed_evidence(self):
  self.claim();result=H.run_approved_background_retry(self.path)
  self.assertEqual(result['status'],'READY');self.assertEqual(self.clicked,1);self.legacy.paste_instruction.assert_not_called()
  self.assertEqual(result['new_ack_turn_key'],'new-ack');self.assertEqual(result['baseline_turn_keys'],['old-ack'])
  self.assertEqual(Path(result['image']).read_bytes(),self.png)
  for key in ('request','permit','claim','once_claim','submission_intent','submit_receipt','dom_evidence'):
   self.assertEqual(sha(result[key+'_path']),result[key+'_sha256'])
  self.assertEqual(H.run_approved_background_retry(self.path),result);self.assertEqual(self.clicked,1);self.unchanged()
 def assert_not_sent(self):
  self.claim();result=H.run_approved_background_retry(self.path)
  self.assertEqual(self.clicked,0);self.assertEqual(result['external_submission_count'],0)
  self.assertFalse((self.directory/'submission_once.json').exists());self.legacy.paste_instruction.assert_not_called();self.unchanged()
  return result
 def test_network_alert_stops_before_send_intent(self):
  self.alerts=['网络错误'];self.assert_not_sent()
 def test_login_alert_stops_before_send_intent(self):
  self.alerts=['请登录'];self.assert_not_sent()
 def test_empty_draft_is_not_filled_or_sent(self):
  self.draft='';self.assertIn('EMPTY_DRAFT',self.assert_not_sent()['error'])
 def test_different_draft_is_never_cleared_or_sent(self):
  self.draft='unrelated user draft';self.claim();out=H.run_approved_background_retry(self.path)
  self.assertEqual(out['status'],'UNKNOWN');self.assertEqual(self.draft,'unrelated user draft');self.assertEqual(self.clicked,0)
 def test_late_original_image_no_new_submission_and_saved_observation(self):
  self.old_available=True;self.claim();out=H.run_approved_background_retry(self.path)
  self.assertEqual(out['status'],'NO_SUBMISSION_ORIGINAL_AVAILABLE');self.assertEqual(self.clicked,0)
  self.assertTrue(Path(out['original_available_path']).is_file());self.assertFalse((self.directory/'submission_once.json').exists())
 def test_uncertain_send_consumes_intent_and_never_clicks_again(self):
  self.fail_click=True;self.claim();out=H.run_approved_background_retry(self.path)
  self.assertEqual(out['status'],'UNKNOWN');self.assertEqual(self.clicked,1);self.assertTrue((self.directory/'submission_once.json').exists())
  self.assertEqual(H.run_approved_background_retry(self.path),out);self.assertEqual(self.clicked,1)
 def test_claimed_request_permission_revoked_gets_unknown_without_sdk(self):
  self.claim()
  with patch.object(H,'_approved_background_retry_permission',side_effect=ValueError('approval withdrawn')):
   value=H.run_approved_background_retry(self.path)
  self.assertEqual(value['status'],'UNKNOWN');self.assertEqual(value['error_code'],'EXPLICIT_RETRY_PREFLIGHT_CHANGED')
  self.assertEqual(value['external_submission_count'],0);self.assertEqual(self.clicked,0)
  self.web.get.assert_not_called();self.assertTrue((self.directory/'rpa_response.json').exists());self.unchanged()
 def test_new_handler_or_execution_cannot_rearm_same_once_key(self):
  self.claim()
  with patch.object(H,'HANDLER_FINGERPRINT','different'):
   self.assertIsNone(H._next_approved_background_retry(self.queue))
  new='e'*32;newdir=self.directory.parent/new;newdir.mkdir();p=newdir/'background_image_request.json'
  request={**self.request,'execution_id':new,'download_dir':str(newdir),'response_path':str(newdir/'rpa_response.json')};p.write_text(json.dumps(request));(newdir/'approved_background_retry_permit.json').write_text('{}')
  ticket={k:request[k] for k in ('action','identity','execution_id','task_id','prompt_id','consent_id','once_key')};ticket['request_path']=str(p);(self.queue/(new+'.json')).write_text(json.dumps(ticket))
  self.assertIsNone(H._next_approved_background_retry(self.queue));self.assertFalse((self.queue/(new+'.claim.json')).exists())
 def test_namespace_cannot_be_downgraded_to_generate_by_deleting_marker(self):
  self.path.write_text(json.dumps({**self.request,'action':'generate'}))
  with self.assertRaisesRegex(ValueError,'DOWNGRADE'):H.read_request(self.path)
  ticket={'action':'generate','execution_id':self.execution,'request_path':str(self.path)};(self.queue/(self.execution+'.json')).write_text(json.dumps(ticket))
  with self.assertRaisesRegex(ValueError,'DOWNGRADE'):H._next_approved_background_retry(self.queue)
 def test_new_ack_requires_unique_new_full_prompt_not_old_or_two_new_matches(self):
  r=H._retry_new_ack(self.baseline,self.baseline,self.request);self.assertIsNone(r)
  after={**self.baseline,'turn_keys':['old-ack','new'],'matches':self.baseline['matches']+[{'turn_key':'new','prompt_exact_count':1,'instruction_normalized':'exact instruction'}]}
  self.assertEqual(H._retry_new_ack(self.baseline,after,self.request),'new')
  with self.assertRaisesRegex(ValueError,'AMBIGUOUS'):H._retry_new_ack(self.baseline,{**after,'matches':after['matches']+[{'turn_key':'new2','prompt_exact_count':1,'instruction_normalized':'exact instruction'}]},self.request)
 def test_late_loading_historical_turn_is_not_a_new_ack(self):
  old=H.APPROVED_RETRY_ORIGINAL_TURN
  after={**self.baseline,'turn_keys':['old-ack',old],'matches':[{'turn_key':old,'prompt_exact_count':1,'instruction_normalized':'exact instruction'}]}
  with self.assertRaisesRegex(ValueError,'AMBIGUOUS'):H._retry_new_ack(self.baseline,after,self.request)
  shifted={**after,'turn_keys':['historic','old-ack','new']}
  with self.assertRaisesRegex(ValueError,'HISTORY'):H._retry_new_ack(self.baseline,shifted,self.request)
 def test_consumed_ticket_skips_db_permission_and_allows_future_poll(self):
  self.claim()
  with patch.object(H,'_approved_background_retry_permission',side_effect=AssertionError('closed consent must not be revisited')):
   self.assertIsNone(H._next_approved_background_retry(self.queue))

class RetryDirectoryDurabilityTests(unittest.TestCase):
 setUp=RetryHandlerTests.setUp
 click=RetryHandlerTests.click
 js=RetryHandlerTests.js
 claim=RetryHandlerTests.claim
 unchanged=RetryHandlerTests.unchanged
 def test_claim_directories_and_submission_parent_sync_before_send(self):
  events=[];real_sync=H._retry_fsync_directory;real_link=H.os.link
  def sync(path):
   events.append(('sync',Path(path),bool((self.directory/'submission_once.json').exists())));return real_sync(path)
  def link(source,target):
   events.append(('link',Path(target),False));return real_link(source,target)
  def click(**kwargs):
   events.append(('click',None,True));self.click(**kwargs)
  self.button.click.side_effect=click
  with patch.object(H,'_retry_fsync_directory',side_effect=sync),patch.object(H.os,'link',side_effect=link):
   self.claim();result=H.run_approved_background_retry(self.path)
  self.assertEqual(result['status'],'READY');self.assertEqual(self.clicked,1)
  base=self.queue/(self.execution+'.claim.json');linked=events.index(('link',base,False))
  self.assertIn(('sync',self.rpa/'approved_background_retry_claims',False),events[:linked]);self.assertIn(('sync',self.rpa,False),events[:linked])
  click_index=events.index(('click',None,True))
  self.assertIn(('sync',self.queue,False),events[linked:click_index]);self.assertIn(('sync',self.directory,True),events[:click_index])
  self.assertIn(('sync',self.directory.parent,True),events[:click_index]);self.assertIn(('sync',self.rpa.parent,True),events[:click_index]);self.unchanged()
 def test_submission_directory_sync_error_prevents_click_and_keeps_once_spent(self):
  self.claim();real_sync=H._retry_fsync_directory
  def fail(path):
   if Path(path)==self.directory and (self.directory/'submission_once.json').exists():raise OSError('directory sync failed')
   return real_sync(path)
  with patch.object(H,'_retry_fsync_directory',side_effect=fail):value=H.run_approved_background_retry(self.path)
  self.assertEqual(value['status'],'UNKNOWN');self.assertEqual(self.clicked,0);self.assertEqual(value['external_submission_count'],0)
  self.assertTrue((self.directory/'submission_once.json').exists());self.assertIsNone(H._next_approved_background_retry(self.queue));self.unchanged()
 def test_queue_claim_sync_error_never_returns_work_to_sdk(self):
  real_sync=H._retry_fsync_directory
  def fail(path):
   if Path(path)==self.queue:raise OSError('queue sync failed')
   return real_sync(path)
  with patch.object(H,'_retry_fsync_directory',side_effect=fail):
   with self.assertRaisesRegex(OSError,'queue sync'):self.claim()
  self.assertEqual(self.clicked,0);self.assertTrue((self.queue/(self.execution+'.claim.json')).exists());self.assertIsNone(H._next_approved_background_retry(self.queue))

class FullResultContractTests(unittest.TestCase):
 setUp=RetryHandlerTests.setUp
 click=RetryHandlerTests.click
 js=RetryHandlerTests.js
 claim=RetryHandlerTests.claim
 unchanged=RetryHandlerTests.unchanged
 def prepare_contract(self):
  C=H._explicit_retry_contract()
  original=Path('/Users/xiaoyao/AI_Video_Factory/storage/rpa/backgrounds/tsk-20261030133950088911-5488ce0a/25da467d3069fcf354ca4ef2598b9e8028b823e57a80005e6a410d66635aeb4e/BG10/background_image_request.json')
  instruction=json.loads(original.read_text())['instruction'];wanted=' '.join(instruction.split())
  b={k:('f'*64 if k.endswith('_sha256') or k=='watermark_fingerprint' else 'fixture-'+k) for k in C.KEYS}
  b.update(task_id=C.TASK,prompt_id=C.PROMPT,original_run_id=C.ORIGINAL_RUN,original_execution_id=C.ORIGINAL_EXEC,original_identity=C.ORIGINAL_IDENTITY,instruction_sha256=C.INSTRUCTION_SHA,conversation_url=C.CHAT,cursor=0)
  saved=self.old/'background_image_request.json';saved.write_bytes(original.read_bytes());(self.old/'background_image.json').write_bytes((original.parent/'background_image.json').read_bytes())
  self.old_before={p:p.read_bytes() for p in self.old.iterdir()}
  b.update(original_files={'request':str(saved)},original_request_sha256=sha(saved),new_reservation_key='new-key',new_reservation_authorization_id='auth',new_reservation_entry_sha256='e'*64)
  b.update(new_execution_id=self.execution,new_run_id='run-new',new_identity=C.ORIGINAL_IDENTITY,consent_id='fixture-consent',original_prompt_turn_key=H.APPROVED_RETRY_ORIGINAL_TURN)
  b['once_key']=C.once_key(b)
  self.directory=self.rpa/'approved_background_retries'/C.TASK/b['once_key']/self.execution;self.directory.mkdir(parents=True)
  self.path=self.directory/'background_image_request.json';b['new_request_path']=str(self.path);self.binding=b
  self.request=H.build_approved_background_retry_request(b,instruction,self.directory);self.path.write_text(json.dumps(self.request))
  self.permit=self.directory/'approved_background_retry_permit.json';common={k:self.request[k] for k in ('action','identity','execution_id','once_key','consent_id','task_id','prompt_id')}
  self.permit.write_text(json.dumps({'schema':'factory.approved-background-retry-permit.v1',**common,'binding':b,'request_sha256':sha(self.path),'max_submissions':1,'new_reservation_key':'new-key','new_reservation_authorization_id':'auth','new_reservation_entry_sha256':'e'*64}))
  self.draft=instruction;self.page.get_url.return_value=C.CHAT
  self.baseline.update(url=C.CHAT,matches=[{'turn_key':'old-ack','prompt_exact_count':1,'instruction_normalized':wanted}])
  self.before.update(url=C.CHAT,instruction_normalized=wanted)
  return C
 def test_actual_handler_artifacts_replay_through_shared_result_validator(self):
  C=self.prepare_contract();b=self.binding
  self.claim();response=H.run_approved_background_retry(self.path)
  self.assertEqual(response['status'],'READY',response.get('error'));self.assertEqual(self.clicked,1)
  proof=C.validate_retry_result(b,response,response['image']);self.assertEqual(proof['status'],'VALIDATED')
  original_ack=Path(response['submit_receipt_path']).read_bytes();ack=json.loads(original_ack);ack['history']['turn_keys']=['old-hidden','old-ack','new-ack']
  Path(response['submit_receipt_path']).write_text(json.dumps(ack));tampered={**response,'submit_receipt_sha256':sha(response['submit_receipt_path'])}
  with self.assertRaises(ValueError):C.validate_retry_result(b,tampered,response['image'])
  Path(response['submit_receipt_path']).write_bytes(original_ack)
  with self.assertRaises(ValueError):C.validate_retry_result(b,dict(response,status='UNKNOWN'),response['image'])
  self.unchanged()

class PreviousHandlerPermitTests(unittest.TestCase):
 def test_907_download_claims_and_permit_do_not_rearm_under_new_source_fingerprint(self):
  from test_late_bound_download import LateBoundDownloadTests
  from app.integrations.background_download_repair import permit_bound_download
  from app.integrations import factory_shadowbot_chatgpt as original
  fixture=LateBoundDownloadTests('runTest');fixture.setUp();self.addCleanup(fixture.doCleanups)
  proof=fixture.proof();self.assertIsNotNone(proof);permit_bound_download(proof)
  # Existing plain and per-907 claims stay byte-identical after a code update.
  legacy=SimpleNamespace(next_request=Mock(return_value=None))
  for old_fp in ('907b78c51b2f','99601b7b0dde'):
   with self.subTest(prior_fingerprint=old_fp):
    permit=fixture.directory/'one_click_download_repair.json';data=json.loads(permit.read_text());data['handler_fingerprint']=old_fp;permit.write_text(json.dumps(data))
    version=fixture.queue/(fixture.request['execution_id']+'.download-recovery-'+old_fp+'.claim.json')
    ticket=json.loads(fixture.recovery_claim.read_text());ticket.update(handler_fingerprint=old_fp);version.write_text(json.dumps(ticket))
    before={p:p.read_bytes() for p in fixture.queue.iterdir()}
    with patch.object(H,'FACTORY_ROOT',fixture.fixture.root),patch.object(H,'legacy_consumer',return_value=legacy),patch.object(H,'_approved_history_retry_module',side_effect=original._approved_history_retry_module):
     self.assertNotEqual(H.HANDLER_FINGERPRINT,old_fp)
     self.assertFalse(H.download_repair_permitted(fixture.directory,fixture.request,expected_action='resume_download_only'))
     self.assertIsNone(H.next_request(str(fixture.queue)))
     self.assertEqual({p:p.read_bytes() for p in fixture.queue.iterdir()},before)
     self.assertFalse((fixture.queue/(fixture.request['execution_id']+'.download-recovery-'+H.HANDLER_FINGERPRINT+'.claim.json')).exists())


class RealJSRetryTests(unittest.TestCase):
 def test_same_text_old_and_new_turn_can_bind_only_explicit_new_pair(self):
  source=r'''const history=HISTORY,bind=BIND;
class N{constructor(a={},t='',children=[]){this.a=a;this.textContent=t;this.children=children;children.forEach(c=>c.parentElement=this);}getAttribute(k){return this.a[k]??null;}querySelectorAll(s){let all=this.children.flatMap(c=>[c,...c.querySelectorAll('*')]);if(s==='*')return all;if(s==='img')return all.filter(c=>c.a.img);if(s.includes('generated-image'))return all.filter(c=>c.a.gallery);return [];}}
const img=Object.assign(new N({img:true}),{complete:true,naturalWidth:941,naturalHeight:1672,currentSrc:'blob:new'});
const old=new N({'data-turn-key':'old'},'exact instruction',[new N({},'exact instruction')]);
const current=new N({'data-turn-key':'new'},'exact instruction created',[new N({},'exact instruction'),new N({gallery:true},'',[img])]);
global.document={querySelectorAll:s=>s==='[data-turn-key]'?[old,current]:[]};global.location={href:'https://chatgpt.com/c/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'};
let r={instruction:'exact instruction',expected_prompt_turn_key:'new'};
const observed=JSON.parse(history(null,JSON.stringify(r))),good=JSON.parse(bind(null,JSON.stringify(r))),oldBound=JSON.parse(bind(null,JSON.stringify({...r,expected_prompt_turn_key:'old'})));
current.children.push(new N({gallery:true},'',[Object.assign(new N({img:true}),{complete:true,naturalWidth:941,naturalHeight:1672,currentSrc:'blob:other'})]));
process.stdout.write(JSON.stringify({observed,good,oldBound,multiple:JSON.parse(bind(null,JSON.stringify(r)))}));'''.replace('HISTORY',H.RETRY_HISTORY).replace('BIND',H.RETRY_BIND_IMAGE)
  out=json.loads(subprocess.run([NODE,'-e',source],check=True,capture_output=True,text=True,timeout=10).stdout)
  self.assertEqual(len(out['observed']['matches']),2);self.assertEqual(out['good']['status'],'READY');self.assertEqual(out['good']['turn_key'],'new')
  self.assertEqual(out['oldBound']['status'],'WAITING');self.assertEqual(out['multiple']['status'],'UNCONFIRMED')
if __name__=='__main__':unittest.main()
