import hashlib,json
from unittest.mock import patch
from app.integrations import approved_history_retry as a
from app.integrations import factory_shadowbot_chatgpt as h
from test_history_hold_diagnostic import HistoryHoldFixture
class ApprovedRetryTests(HistoryHoldFixture):
 def fixture(self):
  self.setup_history();p=self.directory/'rpa_response.json';r=json.loads(p.read_text());r['conversation_url']=self.request['chatgpt_url'];p.write_text(json.dumps(r))
  proof=self.proof();self.assertTrue(proof['history_hold']);self.path=self.directory/'background_image_request.json'
  a.write(self.storage/'rpa/history_retry_authorizations.json',{proof['execution_id']:{**proof,'status':'APPROVED','scope':'SAME_TICKET_RETRY_WITH_DUPLICATE_RISK_ACCEPTED'}})
  return proof
 def test_rearm_preserves_all_receipts_and_is_idempotent(self):
  proof=self.fixture();j=a.prepare(self.storage,self.task['id'],self.run['id'],proof);self.assertEqual(j['status'],'PREPARED')
  for row in j['files']:self.assertEqual(a.sha(row['active']),row['sha256'])
  j=a.resume(self.storage,proof['execution_id']);self.assertEqual(j['status'],'REARMED');self.assertEqual(a.sha(self.directory/'rpa_response.json'),proof['source_response_sha256']);self.assertEqual(a.resume(self.storage,proof['execution_id']),j)
  for row in j['files']:self.assertEqual(a.sha(a.journal_path(self.storage,proof['execution_id']).parent/row['backup']),row['sha256'])
  self.assertFalse(a.authorized_before_send(self.storage,self.path,self.request))
  a.write(self.directory/'one_click_download_repair.json',{'approved_history_retry_id':proof['current_response_sha256']})
  self.assertTrue(a.authorized_before_send(self.storage,self.path,self.request))
  a.write(self.storage/'rpa/history_retry_authorizations.json',{});self.assertFalse(a.authorized_before_send(self.storage,self.path,self.request))
 def test_interrupted_rearm_resumes(self):
  proof=self.fixture();a.prepare(self.storage,self.task['id'],self.run['id'],proof);real=a.os.replace;count=[0]
  def fail(src,dst):
   count[0]+=1
   if count[0]==3:raise OSError('injected')
   return real(src,dst)
  with patch.object(a.os,'replace',side_effect=fail):
   with self.assertRaises(OSError):a.resume(self.storage,proof['execution_id'])
  self.assertIsNotNone(a.pending_for_task(self.storage,self.task['id']));self.assertEqual(a.resume(self.storage,proof['execution_id'])['status'],'REARMED')
 def test_requires_exact_approval_and_untampered_evidence(self):
  proof=self.fixture();bad={**proof,'identity':'wrong'}
  with self.assertRaises(ValueError):a.prepare(self.storage,self.task['id'],self.run['id'],bad)
  a.prepare(self.storage,self.task['id'],self.run['id'],proof);(self.directory/'rpa_response.json').write_text('{}')
  with self.assertRaises(ValueError):a.resume(self.storage,proof['execution_id'])
 def test_dispatcher_selects_scoped_approved_repair(self):
  from app.integrations.production_service import ProductionService
  from types import SimpleNamespace
  from unittest.mock import Mock
  proof=self.fixture();self.run.update(task_id=self.task['id'],stage='background',provider='BackgroundRPAAdapter',status='failed',error_code='LEGACY_STAGE_FAILED',created_at='1');self.task.update(status='FAILED');service=ProductionService.__new__(ProductionService);service.settings=SimpleNamespace(storage_root=self.storage)
  service.repository=SimpleNamespace(state=lambda:{'tasks':[self.task],'runs':[self.run]})
  with patch('app.integrations.production_service.bound_download_proof',return_value=proof):
   plan=service._repair_plan(self.task['id'])
  self.assertEqual(plan['action'],'REARM_APPROVED_HISTORY');self.assertEqual(plan['run_id'],self.run['id'])
 def test_button_dispatch_rearms_before_recovery_without_new_request(self):
  import asyncio
  from types import SimpleNamespace
  from unittest.mock import Mock,AsyncMock
  from app.integrations.production_service import ProductionService
  proof=self.fixture();self.task['status']='FAILED';self.run.update(task_id=self.task['id'],status='failed')
  state={'tasks':[self.task],'runs':[self.run],'batches':[]};service=ProductionService.__new__(ProductionService)
  service.settings=SimpleNamespace(storage_root=self.storage);service.start_lock=asyncio.Lock();service.repository=SimpleNamespace(state=lambda:state)
  service._assert_prompt_sync_no_unknown=Mock();service._serial_guard=Mock();service._external_authorization=Mock(return_value={'ready':True});service._manual_person_review_evidence=Mock()
  group={'cursor':0,'items':[{'task_id':self.task['id'],'person_asset_id':'asset'}]};service._serial_active=Mock(return_value=group);service._recover_bound_background=AsyncMock(return_value={'accepted':True})
  rebound={'system_presubmit':True,**{k:v for k,v in proof.items() if k!='history_hold'}}
  with patch('app.integrations.production_service._serial_unknown_run_blocks',return_value=False),patch('app.integrations.production_service.unresolved_business_tickets',return_value=None),patch('app.integrations.production_service.bound_download_proof',side_effect=[proof,rebound]):
   result=asyncio.run(service._apply_repair_plan(self.task['id'],{'action':'REARM_APPROVED_HISTORY','run_id':self.run['id'],'download_proof':proof}))
  self.assertTrue(result['accepted']);service._recover_bound_background.assert_awaited_once();self.assertEqual(a.read_journal(self.storage,proof['execution_id'])['status'],'REARMED')
 def window_fixture(self):
  proof=self.fixture();a.prepare(self.storage,self.task['id'],self.run['id'],proof);a.resume(self.storage,proof['execution_id'])
  identity={k:self.request[k] for k in ['identity','execution_id']};url=self.request['chatgpt_url'];keys=['turn-one']
  a.write(self.directory/'rpa_response.json',{**identity,'status':'failed','handler_fingerprint':'5e9708358b97','error':'Message:未找到窗口\nCode:100,StackTrace: SDK','recovery':'before_submit','budget_reservation_reused':True,'conversation_url':url})
  a.write(self.directory/'rpa_presubmit_checkpoint.json',{**identity,'status':'verified_not_submitted','instruction_count':0,'turn_keys':keys,'url':url})
  a.write(self.directory/'rpa_submit_receipt.json',{**identity,'status':'click_pending','baseline_turn_keys':keys,'conversation_url':url})
  a.write(self.directory/'rpa_ui_state.json',{'identity':identity['identity'],'status':'submitting','conversation_url':url})
  return proof
 def test_window_failure_requires_exact_chain_and_approval(self):
  proof=self.window_fixture();self.assertTrue(a.window_retry_proof(self.storage,self.path,self.request))
  p=self.directory/'rpa_submit_receipt.json';raw=p.read_text();a.write(p,{**json.loads(raw),'status':'acknowledged'});self.assertFalse(a.window_retry_proof(self.storage,self.path,self.request));p.write_text(raw)
  a.write(self.directory/'one_click_download_repair.json',{'approved_history_retry_id':proof['current_response_sha256']});self.assertTrue(a.authorized_before_send(self.storage,self.path,self.request))
  a.write(self.storage/'rpa/history_retry_authorizations.json',{});self.assertFalse(a.window_retry_proof(self.storage,self.path,self.request))
 def test_completed_send_is_importable_with_exact_journal_authorization(self):
  from test_system_page_one_click_recovery import CompletedSystemRecoveryTests
  original=self.write
  def save(name,value):
   if name=='one_click_download_repair.json':value={**value,'action':'resume_send_only','system_send_recovery':True,'approved_history_retry_id':'approved-id'}
   return original(name,value)
  module=type('ProofModule',(),{'permit_id':staticmethod(lambda *args:'approved-id'),'window_retry_proof':staticmethod(lambda *args:False)})()
  with patch.object(self,'write',side_effect=save),patch.object(h,'_approved_history_retry_module',return_value=module):
   CompletedSystemRecoveryTests.test_completed_image_remains_bound_to_archived_historical_failure(self)
 def test_fresh_configured_ticket_can_reopen_fixed_page_before_input(self):
  import sys
  from types import SimpleNamespace
  self.prep();self.path=self.directory/'background_image_request.json';(self.directory/'rpa_response.json').unlink();page=SimpleNamespace(find_by_css=lambda *a,**k:None)
  get=__import__('unittest.mock',fromlist=['Mock']).Mock(side_effect=[RuntimeError(h.SYSTEM_PAGE_DEBUGGER_ERROR),page]);legacy=SimpleNamespace(fixed_chat_url=lambda x:x,check_conversation=lambda *args:(_ for _ in ()).throw(RuntimeError('STOP_BEFORE_INPUT')),save_response=lambda p,d:None)
  with patch.dict(sys.modules,{'xbot':SimpleNamespace(web=SimpleNamespace(get=get))}),patch.object(h,'_configured_probe_conversation',return_value=True):
   result=h.run_existing_conversation(legacy,self.path,self.request)
   self.assertEqual(result['error'],'STOP_BEFORE_INPUT')
  self.assertEqual(get.call_count,2);self.assertTrue(get.call_args.kwargs['open_page']);self.assertEqual(get.call_args.kwargs['page_url'],self.request['chatgpt_url'])

import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from app.integrations.production_service import ProductionService

class PreviewWindowRecoveryTests(HistoryHoldFixture):
 def preview_failure(self):
  self.prep();self.path=self.directory/'background_image_request.json';identity={k:self.request[k] for k in ['identity','execution_id']};url=self.request['chatgpt_url']
  self.write('rpa_response.json',{**identity,'status':'failed','handler_fingerprint':'5c77b407c72b','error':'Message:未找到窗口\nCode:100,StackTrace: SDK','conversation_url':url})
  self.write('rpa_presubmit_checkpoint.json',{**identity,'status':'verified_not_submitted','instruction_count':0,'url':url})
  self.write('rpa_submit_receipt.json',{**identity,'status':'acknowledged','prompt_turn_key':'new-turn','baseline_turn_keys':['old-turn'],'conversation_url':url})
  self.write('rpa_ui_state.json',{'identity':identity['identity'],'status':'submitted','conversation_url':url})
 def test_submitted_window_failure_allows_only_explicit_download(self):
  from app.integrations.background_download_repair import permit_bound_download
  self.preview_failure();self.assertTrue(h.submitted_window_image_failure(self.path,self.request));proof=self.proof();self.assertTrue(proof['lookup_only']);self.assertFalse(proof['completed'])
  with patch.object(h,'LEGACY_CONSUMER',__import__('pathlib').Path('/Users/example/video_auto/shadowbot_chatgpt.py')):
   self.assertEqual(h.next_request(self.storage/'rpa/rpa_queue'),'');permit_bound_download(proof)
   self.assertEqual(h.next_request(self.storage/'rpa/rpa_queue'),str(self.path));self.assertEqual(h.next_request(self.storage/'rpa/rpa_queue'),'')
  receipt=self.directory/'rpa_submit_receipt.json';d=json.loads(receipt.read_text());a.write(receipt,{**d,'status':'click_pending'});self.assertFalse(h.submitted_window_image_failure(self.path,self.request))
 def test_verified_preview_exports_inline_without_native_click(self):
  page=Mock();legacy=Mock();request={'instruction':'scene'};preview=h.VerifiedInlinePreview(page,legacy,request)
  page.execute_javascript.return_value=json.dumps({'prompt_matches':True,'prompt_count':1,'count':1,'src':'blob:bound'});preview.click();page.click.assert_not_called();page.find_by_css.assert_not_called()
  page.execute_javascript.return_value=json.dumps({'prompt_matches':False,'prompt_count':0,'count':0})
  with self.assertRaisesRegex(RuntimeError,h.IDENTITY_UNCONFIRMED):preview.click()
 def test_download_lookup_recovers_bound_background_without_any_cutout_fallback(self):
  self.preview_failure();self.task['status']='FAILED';self.run.update(task_id=self.task['id'],status='failed',stage='background',provider='BackgroundRPAAdapter',error_code='LEGACY_STAGE_FAILED',created_at='1')
  state={**self.state,'tasks':[self.task],'runs':[self.run]};service=ProductionService.__new__(ProductionService);service.settings=self.settings;service.repository=SimpleNamespace(state=lambda:state);service._assert_prompt_sync_no_unknown=Mock()
  self.assertEqual(service._repair_plan(self.task['id'])['action'],'RECOVER_BOUND_BACKGROUND')
 def test_attach_waits_for_the_configured_conversation_before_use(self):
  old=Mock();new=Mock();xbot=SimpleNamespace(web=SimpleNamespace(get=Mock(return_value=new)));legacy=SimpleNamespace(check_conversation=Mock(side_effect=[ValueError('rpa_fixed_chat_required: temporary'),None]),fixed_chat_url=lambda x:x);request={'chatgpt_url':'https://chatgpt.com/c/configured'}
  with patch.object(h,'_configured_probe_conversation',return_value=True):self.assertIs(h.ensure_fixed_page_ready(xbot,old,legacy,request),new)
  self.assertEqual(xbot.web.get.call_args.kwargs['page_url'],request['chatgpt_url']);self.assertTrue(xbot.web.get.call_args.kwargs['open_page'])
  legacy.check_conversation.side_effect=RuntimeError('different failure');xbot.web.get.reset_mock()
  with self.assertRaisesRegex(RuntimeError,'different failure'):h.ensure_fixed_page_ready(xbot,old,legacy,request)
  xbot.web.get.assert_not_called()
 def test_download_attachment_error_preserves_original_submitted_proof(self):
  self.preview_failure();response=self.directory/'rpa_response.json';original=response.read_bytes();archive=self.directory/('rpa_response_'+self.request['execution_id']+'_download_control_failed.json');archive.write_bytes(original)
  d=json.loads(original);a.write(response,{**d,'error':'rpa_fixed_chat_required: temporary page','recovery':'download_only','paid_requests':0})
  self.assertTrue(h.submitted_window_image_failure(self.path,self.request));self.assertTrue(self.proof()['lookup_only'])
  a.write(archive,{**d,'identity':'other'});self.assertFalse(h.submitted_window_image_failure(self.path,self.request))

from unittest.mock import AsyncMock
class BoundDownloadWatcherTests(unittest.IsolatedAsyncioTestCase):
 def fixture(self):
  service=ProductionService.__new__(ProductionService);intent={'status':'PENDING','run_id':'run','identity':'identity','execution_id':'execution','prompt_id':'prompt','person_asset_id':'person'}
  task={'id':'task','context':{'production':{'current_person_asset_id':'person','bound_download_recovery':intent}}};state={'tasks':[task],'runs':[{'id':'run','task_id':'task','status':'failed'}]}
  service.settings=SimpleNamespace();service.repository=SimpleNamespace(state=lambda:state,mutate=lambda f:f(state));service.continue_task=AsyncMock(return_value={'accepted':True,'batch_id':'batch'});service.launch=AsyncMock()
  return service,state,intent
 async def test_only_completed_exact_ticket_resumes_once(self):
  service,state,intent=self.fixture();proof={**intent,'completed':False}
  with patch('app.integrations.production_service.bound_download_proof',return_value=proof):await service._resume_completed_bound_downloads()
  service.continue_task.assert_not_awaited()
  with patch('app.integrations.production_service.bound_download_proof',return_value={**proof,'completed':True,'execution_id':'other'}):await service._resume_completed_bound_downloads()
  service.continue_task.assert_not_awaited()
  with patch('app.integrations.production_service.bound_download_proof',return_value={**proof,'completed':True,'image_sha256':'sha'}):
   await service._resume_completed_bound_downloads();await service._resume_completed_bound_downloads()
  service.continue_task.assert_awaited_once_with('task',stage='background',prompt_id='prompt',explicit=True);service.launch.assert_awaited_once_with('batch');self.assertEqual(intent['status'],'CONSUMED')
 async def test_person_change_or_live_run_never_dispatches(self):
  service,state,intent=self.fixture();state['tasks'][0]['context']['production']['current_person_asset_id']='other'
  with patch('app.integrations.production_service.bound_download_proof') as proof:await service._resume_completed_bound_downloads();proof.assert_not_called()
  state['tasks'][0]['context']['production']['current_person_asset_id']='person';state['runs'][0]['status']='running'
  await service._resume_completed_bound_downloads();service.continue_task.assert_not_awaited()
