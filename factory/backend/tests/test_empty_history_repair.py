import json,unittest
from unittest.mock import patch,Mock,AsyncMock
from types import SimpleNamespace
from app.integrations import empty_history_repair as e
from app.integrations.production_service import ProductionService
from test_history_hold_diagnostic import HistoryHoldFixture
class EmptyHistoryTests(HistoryHoldFixture):
 def fixture(self):
  self.prep();self.path=self.directory/'background_image_request.json';r=self.request
  self.write('rpa_response.json',{'identity':r['identity'],'execution_id':r['execution_id'],'status':'failed','handler_fingerprint':'f8f27559a1ee','conversation_url':r['chatgpt_url'],'send_readiness':{'turn_count':0,'instruction_count':0,'url':r['chatgpt_url']},'error':e.ERROR})
  side=json.loads((self.directory/'background_image.json').read_text());side.update(status='failed',error=e.ERROR);self.write('background_image.json',side)
  proof=e.proof(self.path,self.storage);self.assertIsNotNone(proof);return {**proof,'prompt_id':'prompt-unit','ordinal':2}
 def test_exact_preinput_proof_rejects_any_submission_evidence(self):
  proof=self.fixture()
  for n in ['rpa_ui_state.json','rpa_presubmit_checkpoint.json','rpa_submit_receipt.json','rpa_generated_image.json']:
   p=self.directory/n;p.write_text('{}');self.assertIsNone(e.proof(self.path,self.storage));p.unlink()
  p=self.directory/'rpa_response.json';d=json.loads(p.read_text());d['send_readiness']['instruction_count']=1;p.write_text(json.dumps(d));self.assertIsNone(e.proof(self.path,self.storage))
 def test_rearm_preserves_identity_and_three_receipts_without_queueing(self):
  proof=self.fixture();before=self.path.read_bytes();j=e.rearm(self.storage,self.task['id'],self.run['id'],proof)
  self.assertEqual(j['status'],'REARMED');self.assertEqual(self.path.read_bytes(),before);self.assertEqual(j['prompt_id'],'prompt-unit');self.assertEqual(e.rearm(self.storage,self.task['id'],self.run['id'],proof),j)
  for row in j['files']:
   self.assertFalse(__import__('pathlib').Path(row['active']).exists());self.assertEqual(e.sha(e.journal_path(self.storage,self.run['id']).parent/row['backup']),row['sha256'])
  e.consumed(self.storage,self.run['id']);self.assertIsNone(e.pending(self.storage,self.task['id']))
 def test_interruption_can_resume_before_requeue(self):
  proof=self.fixture();real=e.os.replace;calls=[0]
  def replace(a,b):
   calls[0]+=1
   if calls[0]==3:raise OSError('injected')
   return real(a,b)
  with patch.object(e.os,'replace',side_effect=replace):
   with self.assertRaises(OSError):e.rearm(self.storage,self.task['id'],self.run['id'],proof)
  self.assertIsNotNone(e.pending(self.storage,self.task['id']));self.assertEqual(e.rearm(self.storage,self.task['id'],self.run['id'],proof)['status'],'REARMED')
 def test_unknown_failure_plan_is_narrowly_reclassified(self):
  proof=self.fixture();self.task['status']='WAITING_MANUAL';self.run.update(task_id=self.task['id'],status='waiting_review',error_code='UNKNOWN_EXTERNAL_REQUEST',created_at='1')
  service=ProductionService.__new__(ProductionService);service.settings=self.settings;service.repository=SimpleNamespace(state=lambda:{**self.state,'tasks':[self.task],'runs':[self.run]})
  self.assertEqual(service._repair_plan(self.task['id'])['action'],'REARM_EMPTY_HISTORY')
  p=self.directory/'rpa_response.json';d=json.loads(p.read_text());d['send_readiness']['turn_count']=1;p.write_text(json.dumps(d));self.assertEqual(service._repair_plan(self.task['id'])['action'],'CONFIRM_EXTERNAL')
 def test_button_preserves_misclassification_audit_and_queues_same_ticket(self):
  import asyncio
  self.fixture();self.task['status']='WAITING_MANUAL';self.task['context']['production']={'current_person_asset_id':'person'};self.run.update(task_id=self.task['id'],status='waiting_review',error_code='UNKNOWN_EXTERNAL_REQUEST',created_at='1',logs=[])
  proof=self.proof();state={**self.state,'tasks':[self.task],'runs':[self.run],'batches':[],'audits':[]};service=ProductionService.__new__(ProductionService);service.settings=self.settings;service.start_lock=asyncio.Lock()
  service.repository=SimpleNamespace(state=lambda:state,mutate=lambda f:f(state));group={'cursor':0,'items':[{'task_id':self.task['id'],'person_asset_id':'person'}]};service._serial_active=Mock(return_value=group);service._manual_person_review_evidence=Mock();service._external_authorization=Mock(return_value={'ready':True});service.continue_task=AsyncMock(return_value={'accepted':True,'batch_id':'batch'})
  result=asyncio.run(service._apply_repair_plan(self.task['id'],{'action':'REARM_EMPTY_HISTORY','run_id':self.run['id'],'download_proof':proof}))
  self.assertTrue(result['accepted']);self.assertEqual(self.run['error_code'],'BACKGROUND_HISTORY_NOT_READY');self.assertEqual(self.task['context']['production']['empty_history_repairs'][0]['original_error_code'],'UNKNOWN_EXTERNAL_REQUEST')
  service.continue_task.assert_awaited_once_with(self.task['id'],stage='background',prompt_id='prompt-unit',explicit=True)
  archived=json.loads((e.journal_path(self.storage,self.run['id']).parent/'receipt-2.json').read_text());self.assertEqual(archived['identity'],self.request['identity']);self.assertEqual(archived['error'],e.ERROR)
 def test_current_model_exhaustion_stops_before_input(self):
  from app.integrations import factory_shadowbot_chatgpt as h
  with patch.object(h,'_visible_alerts',return_value=['factory_model_usage_exhausted']):
   with self.assertRaisesRegex(RuntimeError,'chatgpt_usage_exhausted'):h._business_page_guard(Mock(),Mock(),{})

 def test_shutdown_exception_requires_finished_process_and_exact_preinput_files(self):
  import importlib.util,shutil
  from pathlib import Path
  self.fixture();path=Path(e.__file__).resolve().parents[3]/'scripts/factory_launcher.py'
  spec=importlib.util.spec_from_file_location('launcher_preinput_test',path);launcher=importlib.util.module_from_spec(spec);spec.loader.exec_module(launcher)
  helper=self.root/'backend/app/integrations/empty_history_repair.py';helper.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(e.__file__,helper)
  shutil.copy2(Path(e.__file__).with_name('factory_shadowbot_chatgpt.py'),helper.with_name('factory_shadowbot_chatgpt.py'))
  (self.root/'config').mkdir(exist_ok=True);(self.root/'config/launcher.local.json').write_text(json.dumps({'storage_root':'storage'}))
  row={**self.run,'task_id':self.task['id'],'provider':'BackgroundRPAAdapter','stage':'background','status':'waiting_review','error_code':'UNKNOWN_EXTERNAL_REQUEST','exit_code':2,'finished_at':'2026-10-28','pid':999999}
  with patch.object(launcher,'ROOT',self.root),patch.object(launcher,'process_exited',return_value=True):
   self.assertTrue(launcher.stopped_preinput_history_receipt(row));(self.directory/'rpa_submit_receipt.json').write_text('{}');self.assertFalse(launcher.stopped_preinput_history_receipt(row))
  with patch.object(launcher,'process_exited',return_value=False):self.assertFalse(launcher.stopped_preinput_history_receipt(row))

class EmptyAutoRecoveryTests(unittest.IsolatedAsyncioTestCase):
 async def test_requires_opt_in_current_person_and_exact_known_plan(self):
  service=ProductionService.__new__(ProductionService);task={'id':'task','context':{'production':{'current_person_asset_id':'person','empty_history_auto_repair':{'enabled':True,'person_asset_id':'person','last_attempt_at':'2020-01-01T00:00:00+00:00'}}}};state={'tasks':[task],'runs':[],'batches':[]}
  service.repository=SimpleNamespace(state=lambda:state);service._serial_active=Mock(return_value={'cursor':0,'items':[{'task_id':'task'}]});service.repair_plan=Mock(return_value={'action':'CONFIRM_EXTERNAL'});service.repair=AsyncMock(return_value={'accepted':True,'batch_id':'batch'});service.launch=AsyncMock()
  await service._resume_known_empty_history();service.repair.assert_not_awaited()
  service.repair_plan.return_value={'action':'REARM_EMPTY_HISTORY'};await service._resume_known_empty_history();service.repair.assert_awaited_once_with('task');service.launch.assert_awaited_once_with('batch')
  service.repair.reset_mock();task['context']['production']['current_person_asset_id']='changed';await service._resume_known_empty_history();service.repair.assert_not_awaited()
