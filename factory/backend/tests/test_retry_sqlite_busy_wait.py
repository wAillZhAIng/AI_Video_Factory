"""Real isolated SQLite locks; no production writes, SDK or provider calls."""
import importlib.util,json,sqlite3,tempfile,threading,time,unittest
from pathlib import Path
from unittest.mock import patch
SOURCE=Path(__file__).resolve().parents[1]/'app/integrations/factory_shadowbot_chatgpt.py'
spec=importlib.util.spec_from_file_location('retry_busy_handler',SOURCE);H=importlib.util.module_from_spec(spec);spec.loader.exec_module(H)
class BusyWaitTests(unittest.TestCase):
 def setUp(self):
  temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup);self.root=Path(temp.name).resolve();(self.root/'backend').mkdir();self.storage=self.root/'storage';self.storage.mkdir();self.path=self.root/'backend/factory.db'
  with sqlite3.connect(self.path) as db:
   db.execute('CREATE TABLE tasks(id,status,current_stage,execution_mode,project_id,source_video_id,country,keyword,collector_result,context)')
   c={'production':{'explicit_background_retry':{'binding':{'new_execution_id':'b'*32,'batch_id':'batch'},'status':'PENDING_SUBMISSION'}},'person_serial_queues':[]}
   db.execute('INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?,?)',('task','WAITING_MANUAL','background','integration','p','s','MX','toy','{}',json.dumps(c)))
   for table in ('video_assets','reviews','audit_logs','prompts'):db.execute('CREATE TABLE '+table+'(id,task_id)')
   db.execute('CREATE TABLE processing_runs(id,task_id,status,error_code)');db.execute('CREATE TABLE production_batches(id,status,task_ids)')
  p=patch.object(H,'FACTORY_ROOT',self.root);p.start();self.addCleanup(p.stop)
 def snapshot(self):return list(H._explicit_retry_db_snapshots(self.storage,execution='b'*32))
 def test_real_writer_lock_longer_than_original_three_seconds_waits_and_reads(self):
  lock=sqlite3.connect(self.path,check_same_thread=False);lock.execute('BEGIN EXCLUSIVE')
  release=threading.Timer(3.3,lock.rollback);release.start()
  try:result=self.snapshot()
  finally:release.join();lock.close()
  self.assertEqual(len(result),1);self.assertEqual(result[0][1]['id'],'task')
 def test_still_locked_reaches_explicit_bound_and_never_returns_fake_snapshot(self):
  lock=sqlite3.connect(self.path);lock.execute('BEGIN EXCLUSIVE')
  try:
   with patch.object(H,'EXPLICIT_RETRY_DATABASE_TIMEOUT_SECONDS',0.05):
    with self.assertRaisesRegex(sqlite3.OperationalError,'locked'):self.snapshot()
  finally:lock.rollback();lock.close()
 def test_non_busy_sql_error_is_preserved(self):
  with sqlite3.connect(self.path) as db:db.execute('DROP TABLE tasks')
  with self.assertRaisesRegex(sqlite3.OperationalError,'no such table'):self.snapshot()
if __name__=='__main__':unittest.main()
