"""Isolated queue exclusion boundaries, no SDK or actual budget/request writes."""
import json,sqlite3,tempfile,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock,patch
from test_approved_background_retry_handler import H,load
R=load('shadowbot_runtime_repair')
class RetryRuntimeTests(unittest.TestCase):
 def setUp(self):
  tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup);self.root=Path(tmp.name).resolve();self.storage=self.root/'storage';self.queue=self.storage/'rpa/rpa_queue';self.queue.mkdir(parents=True)
  self.old='a'*32;self.new='b'*32;self.once='c'*64;self.identity='d'*64
  self.oldpath=self.storage/'rpa/backgrounds/task/old/BG10/background_image_request.json'
  self.newpath=self.storage/'rpa/approved_background_retries/task'/self.once/self.new/'background_image_request.json'
  self.b={'task_id':'task','original_run_id':'oldrun','original_execution_id':self.old,'original_identity':self.identity,'original_request_path':str(self.oldpath),'new_run_id':'newrun','new_execution_id':self.new,'new_identity':self.identity,'new_request_path':str(self.newpath),'once_key':self.once}
  for ex,p,action in ((self.old,self.oldpath,'generate'),(self.new,self.newpath,'approved_background_retry')):
   p.parent.mkdir(parents=True);p.write_text(json.dumps({'execution_id':ex,'identity':self.identity,'action':action}));(self.queue/(ex+'.json')).write_text(json.dumps({'request_path':str(p),'execution_id':ex,'identity':self.identity,'action':action}))
  (self.oldpath.parent/'rpa_response.json').write_text(json.dumps({'status':'failed','execution_id':self.old,'identity':self.identity}))
  self.contract=SimpleNamespace(validate_retry_result=Mock(return_value=True))
  for p in (patch('app.integrations.factory_shadowbot_chatgpt',H,create=True),patch.object(H,'FACTORY_ROOT',self.root),patch.object(H,'_approved_background_retry_permission',return_value=(self.newpath,json.loads(self.newpath.read_text()),self.b)),patch.object(H,'_explicit_retry_contract',return_value=self.contract),patch.object(R,'_explicit_retry_desktop',return_value=H),patch.object(R,'_reconciled_existing_ticket_requests',return_value={})):
   p.start();self.addCleanup(p.stop)
 def check(self,allowed=True):return R.unresolved_business_tickets(self.storage,**({'allowed_explicit_retry':{'binding':self.b}} if allowed else {}))
 def test_only_explicit_prepared_send_temporarily_allows_exact_old_and_new(self):
  self.assertEqual(self.check(False),'RPA_BUSINESS_REQUEST_UNCONFIRMED');self.assertIsNone(self.check())
 def test_unrelated_third_unknown_is_never_waived(self):
  ex='e'*32;p=self.storage/'rpa/backgrounds/other/BG01/background_image_request.json';p.parent.mkdir(parents=True);p.write_text(json.dumps({'execution_id':ex,'identity':self.identity}));(self.queue/(ex+'.json')).write_text(json.dumps({'request_path':str(p),'execution_id':ex,'identity':self.identity}))
  self.assertEqual(self.check(),'RPA_BUSINESS_REQUEST_UNCONFIRMED')
 def test_send_intent_without_final_result_cannot_restart_or_probe(self):
  (self.newpath.parent/'submission_once.json').write_text('{}');self.assertEqual(self.check(),'RPA_BUSINESS_REQUEST_UNCONFIRMED');self.assertEqual(self.check(False),'RPA_BUSINESS_REQUEST_UNCONFIRMED')
 def test_new_unknown_stays_blocking_despite_old_consent(self):
  (self.newpath.parent/'rpa_response.json').write_text(json.dumps({'status':'UNKNOWN','identity':self.identity,'execution_id':self.new}));self.assertEqual(self.check(),'RPA_BUSINESS_REQUEST_UNCONFIRMED');self.contract.validate_retry_result.assert_not_called()
 def test_ready_still_requires_full_result_validator(self):
  (self.newpath.parent/'rpa_response.json').write_text(json.dumps({'status':'READY','identity':self.identity,'execution_id':self.new,'image':str(self.newpath.parent/'background.png')}));self.assertIsNone(self.check());self.contract.validate_retry_result.assert_called_once()
  self.contract.validate_retry_result.side_effect=ValueError('changed evidence');self.assertEqual(self.check(),'RPA_BUSINESS_REQUEST_UNCONFIRMED')
 def test_permission_revoke_or_identity_change_is_not_waived(self):
  with patch.object(H,'_approved_background_retry_permission',side_effect=ValueError('revoked')):self.assertEqual(self.check(),'RPA_BUSINESS_REQUEST_UNCONFIRMED')
  with patch.object(H,'_approved_background_retry_permission',return_value=(self.newpath,{},dict(self.b,once_key='changed'))):self.assertEqual(self.check(),'RPA_BUSINESS_REQUEST_UNCONFIRMED')
 def test_consumed_map_requires_exact_canonical_and_new_ready(self):
  state={};task={'id':'task'};record={'binding':self.b};proof={**{k:self.b[k] for k in ('original_run_id','original_execution_id','new_run_id','new_execution_id','once_key')},'original_request_path':str(self.oldpath),'new_request_path':str(self.newpath),'original_identity':self.identity,'new_identity':self.identity}
  self.contract.reconciled_explicit_background_retry=Mock(return_value=proof)
  with patch.object(H,'_explicit_retry_db_snapshots',return_value=[(state,task,record)]):
   self.assertEqual(R._reconciled_explicit_retry_ticket_requests(self.storage),{})
   output=self.newpath.parent/'rpa_response.json';output.write_text(json.dumps({'status':'READY','identity':self.identity,'execution_id':self.new}));result=R._reconciled_explicit_retry_ticket_requests(self.storage)
   self.assertEqual(set(result),{self.old,self.new})
   output.write_text(json.dumps({'status':'UNKNOWN','identity':self.identity,'execution_id':self.new}));self.assertEqual(R._reconciled_explicit_retry_ticket_requests(self.storage),{})
   output.write_text(json.dumps({'status':'READY','identity':self.identity,'execution_id':self.new}));self.contract.reconciled_explicit_background_retry.return_value=dict(proof,original_execution_id='foreign');self.assertEqual(R._reconciled_explicit_retry_ticket_requests(self.storage),{})
 def test_pending_never_gets_a_persistent_canonical_exception(self):
  self.contract.reconciled_explicit_background_retry=Mock(return_value=None)
  with patch.object(H,'_explicit_retry_db_snapshots',return_value=[({}, {'id':'task'}, {'binding':self.b})]):self.assertEqual(R._reconciled_explicit_retry_ticket_requests(self.storage),{})


class RetrySQLiteProjectionTests(unittest.TestCase):
 def test_sdk_snapshot_reads_bounded_current_proofs_and_global_holds_without_ai_history(self):
  temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup);root=Path(temp.name).resolve();(root/'backend').mkdir();storage=root/'storage';storage.mkdir()
  record={'status':'PENDING_SUBMISSION','binding':{'new_execution_id':'b'*32,'batch_id':'batch'}}
  context={'production':{'explicit_background_retry':record},'task_context':{'keyword':'toy'},'source_watermark_reviews':[{'approved':True}],'production_rules':{'strict':True},'person_serial_queues':[{'id':'fifo'}],'ai_cutout':{'secret_large_history':'x'*100000}}
  dbpath=root/'backend/factory.db'
  with sqlite3.connect(dbpath) as db:
   db.execute('CREATE TABLE tasks(id,status,current_stage,execution_mode,project_id,source_video_id,country,keyword,collector_result,context)')
   db.execute('INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?,?)',('task','WAITING_MANUAL','background','integration','project','source','MX','toy','{"ok":true}',json.dumps(context)))
   db.execute('INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?,?)',('other','PAUSED','source_review','integration','p','s','MX','other','{}',json.dumps({'person_serial_queues':[{'id':'other-fifo'}],'ai_cutout':{'never_read':True}})))
   for table in ('video_assets','reviews','audit_logs','prompts'):db.execute('CREATE TABLE '+table+'(id,task_id,issues,legacy_reference)')
   db.execute('INSERT INTO video_assets VALUES(?,?,?,?)',('person','task','[]','{"source_sha256":"sourcehash"}'))
   db.execute('CREATE TABLE processing_runs(id,task_id,status,error_code,input_assets,output_assets)')
   db.executemany('INSERT INTO processing_runs VALUES(?,?,?,?,?,?)',[('old','task','waiting_review','UNKNOWN_EXTERNAL_REQUEST','[]','[]'),('new','task','queued',None,'[]','[]'),('unknown-other','other','waiting_review','UNKNOWN_EXTERNAL_RESULT','[]','[]'),('active-other','other','running',None,'[]','[]'),('unknown-status-only','other','UNKNOWN_EXTERNAL_RESULT',None,'[]','[]'),('unknown-status-lower','other','unknown_external_request',None,'[]','[]'),('irrelevant','other','success',None,'[]','[]')])
   db.execute('ALTER TABLE processing_runs ADD COLUMN resource_info TEXT');db.execute("UPDATE processing_runs SET resource_info=? WHERE id='new'",(json.dumps({'explicit_background_retry':{'once_key':'c'*64,'execution_id':'b'*32}}),))
   db.execute('CREATE TABLE production_batches(id,status,task_ids,items)');db.execute('INSERT INTO production_batches VALUES(?,?,?,?)',('batch','COMPLETED_WITH_ERRORS','["task"]','[]'))
  with patch.object(H,'FACTORY_ROOT',root):values=list(H._explicit_retry_db_snapshots(storage,execution='b'*32))
  self.assertEqual(len(values),1);state,task,saved=values[0]
  self.assertNotIn('ai_cutout',task['context']);self.assertEqual(task['collector_result'],{'ok':True});self.assertEqual(saved,record)
  self.assertEqual(state['assets'][0]['legacy_reference'],{'source_sha256':'sourcehash'})
  self.assertEqual({r['id'] for r in state['runs']},{'old','new','unknown-other','active-other','unknown-status-only','unknown-status-lower'})
  self.assertTrue(all(r['input_assets']==[] and r['output_assets']==[] for r in state['runs']))
  self.assertEqual(next(r for r in state['runs'] if r['id']=='new')['resource_info'],{'explicit_background_retry':{'once_key':'c'*64,'execution_id':'b'*32}})
  self.assertEqual(state['tasks'][1],{'id':'other','status':'PAUSED','current_stage':'source_review','execution_mode':'integration','context':{'person_serial_queues':[{'id':'other-fifo'}]}})
  with sqlite3.connect(dbpath) as db:db.execute("UPDATE tasks SET status='QUARANTINED',current_stage='collector' WHERE id='other'")
  with patch.object(H,'FACTORY_ROOT',root):again=list(H._explicit_retry_db_snapshots(storage,execution='b'*32))[0][0]
  self.assertEqual(again['tasks'][1]['status'],'QUARANTINED');self.assertEqual(again['tasks'][1]['current_stage'],'collector');self.assertNotIn('ai_cutout',again['tasks'][1].get('context',{}))

class RetryBG09MergeTests(unittest.TestCase):
 def test_new_consumed_map_merges_with_existing_bg09_without_replacing_it(self):
  from test_runtime_existing_image_adoption import RuntimeAdoptionQueueTests
  from app.integrations import existing_background_adoption as oldcontract
  old=RuntimeAdoptionQueueTests('runTest');old.setUp();self.addCleanup(old.doCleanups)
  added={'e'*32:{'request_path':str(old.storage/'rpa/backgrounds/task/BG10/background_image_request.json'),'identity':'1'*64},'f'*32:{'request_path':str(old.storage/'rpa/approved_background_retries/task/once/new/background_image_request.json'),'identity':'2'*64}}
  with patch('app.integrations.factory_shadowbot_chatgpt',H,create=True),patch.object(H,'FACTORY_ROOT',old.root),patch.object(oldcontract,'reconciled_existing_background',side_effect=old.canonical),patch.object(R,'_reconciled_explicit_retry_ticket_requests',return_value=added):
   combined=R._reconciled_existing_ticket_requests(old.storage)
  self.assertEqual(set(combined),{old.old,old.new,*added});self.assertEqual(combined[old.old]['request_path'],str(old.original));self.assertEqual(combined[old.new]['request_path'],str(old.export));self.assertEqual({k:combined[k] for k in added},added)

class RetryResidentOldHandlerTests(unittest.TestCase):
 def test_new_runtime_methods_ignore_preloaded_907_app_module(self):
  import sys
  stale=SimpleNamespace(HANDLER_FINGERPRINT='907b78c51b2f')
  with patch('app.integrations.factory_shadowbot_chatgpt',stale,create=True),patch.dict(sys.modules,{'app.integrations.factory_shadowbot_chatgpt':stale}):
   fresh=R._explicit_retry_desktop()
   self.assertIsNot(fresh,stale);self.assertTrue(callable(fresh._approved_background_retry_permission));self.assertTrue(callable(fresh._explicit_retry_contract))
   self.assertNotEqual(fresh.HANDLER_FINGERPRINT,'907b78c51b2f')

if __name__=='__main__':unittest.main()
