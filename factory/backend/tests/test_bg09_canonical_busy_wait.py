"""Real SQLite writer blocks canonical before sender read; no provider calls."""
import importlib.util,sqlite3,threading,unittest
from pathlib import Path
from unittest.mock import patch
import test_runtime_existing_image_adoption as fixtures
from app.integrations import existing_background_adoption as contract
SOURCE=Path(__file__).resolve().parents[1]/'app/integrations/shadowbot_runtime_repair.py'
spec=importlib.util.spec_from_file_location('canonical_wait_runtime',SOURCE);R=importlib.util.module_from_spec(spec);spec.loader.exec_module(R)
class CanonicalBusyWaitTests(unittest.TestCase):
 def test_canonical_waits_past_old_three_second_lock_and_keeps_bg09_resolution(self):
  f=fixtures.RuntimeAdoptionQueueTests('runTest');f.setUp();self.addCleanup(f.doCleanups)
  a='e'*32;b='f'*32;old=f.storage/'rpa/backgrounds/task/BG10/background_image_request.json';new=f.storage/'rpa/approved_background_retries/task/once/new/background_image_request.json'
  f.write_ticket(a,old,'1'*64,'failed');f.write_ticket(b,new,'1'*64,'UNKNOWN',action='approved_background_retry')
  def sender_after_lock(storage,expected):
   with sqlite3.connect(f.database,timeout=180) as db:self.assertEqual(db.execute('SELECT count(*) FROM tasks').fetchone()[0],1)
   return {a:{'request_path':str(old),'identity':'1'*64},b:{'request_path':str(new),'identity':'1'*64}}
  lock=sqlite3.connect(f.database,check_same_thread=False);lock.execute('BEGIN EXCLUSIVE');release=threading.Timer(3.3,lock.rollback);release.start()
  try:
   with patch.object(contract,'reconciled_existing_background',side_effect=f.canonical) as canonical,patch.object(R,'_authorized_explicit_retry_ticket_requests',side_effect=sender_after_lock):
    reason=R.unresolved_business_tickets(f.storage,allowed_explicit_retry={'binding':{}})
   self.assertIsNone(reason);canonical.assert_called_once()
  finally:release.join();lock.close()
if __name__=='__main__':unittest.main()
