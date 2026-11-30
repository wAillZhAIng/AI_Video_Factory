"""UNIT_ONLY: closed local post-send worker permits only Web maintenance."""
import copy,hashlib,unittest
from unittest.mock import patch
import test_launcher_zero_submit_maintenance as base
launcher=base.launcher
runtime=base.base.base.runtime
class SentImageMaintenanceTests(unittest.TestCase):
 def setUp(self):
  base.ZeroSubmitMaintenanceTests.setUp(self)
  self.terminal=copy.deepcopy(self.zero);self.terminal['policy']='bg10-same-intent-retained-tail-image-recovery-v1'
  self.zero_loader.return_value=None
  self.context['production']['one_click_repair']['action']='RESUME_EXPLICIT_BG10_GUARD';self.save_context()
  p=patch.object(runtime,'_sent_image_recovery_maintenance',return_value=self.terminal,create=True)
  self.terminal_loader=p.start();self.addCleanup(p.stop)
  def guard(storage,**kw):
   if ((kw.get('allowed_system_presubmit') or {}).get('execution_id')==self.proof['execution_id']
       and kw.get('allowed_sent_image_maintenance')==self.terminal and 'allowed_zero_submit_maintenance' not in kw):return None
   return 'RPA_BUSINESS_REQUEST_UNCONFIRMED'
  self.guard.side_effect=guard
 save_context=base.ZeroSubmitMaintenanceTests.save_context
 def allowed(self):return launcher.stopped_sent_image_terminal_receipt(self.new,database=self.db)
 def test_exact_terminal_chain_and_finished_originals_permit_web_stop_only(self):
  before={p:p.read_bytes() for p in self.storage.rglob('*') if p.is_file()};digest=hashlib.sha256(self.db.read_bytes()).hexdigest()
  self.assertTrue(self.allowed());self.assertFalse(launcher.stopped_zero_submit_preflight_receipt(self.new,database=self.db))
  self.assertEqual(launcher.active_work(self.db),[])
  self.assertEqual(before,{p:p.read_bytes() for p in self.storage.rglob('*') if p.is_file()});self.assertEqual(digest,hashlib.sha256(self.db.read_bytes()).hexdigest())
  self.assertTrue(all(c.args==('GET','/api/v1/system/state') for c in self.client.request.call_args_list))
 def test_no_terminal_proof_wrong_policy_and_active_local_lifetime_still_block(self):
  self.terminal_loader.return_value=None;self.assertFalse(self.allowed())
  self.terminal_loader.return_value={**self.terminal,'policy':'bg10-same-claim-canonical-lock-guard-resume-v1'};self.assertFalse(self.allowed())
  self.terminal_loader.return_value=self.terminal
  for key,value in [('pid',123),('exit_code',0),('status','running'),('finished_at',None)]:
   self.assertFalse(launcher.stopped_sent_image_terminal_receipt({**self.new,key:value},database=self.db))
 def test_sent_policy_does_not_accept_either_prior_zero_send_action(self):
  for action in ('RETRY_EXPLICIT_BG10_ONCE','RESUME_EXPLICIT_BG10_PREFLIGHT'):
   self.context['production']['one_click_repair']['action']=action;self.save_context();self.assertFalse(self.allowed())
 def test_other_unknown_or_unverified_original_or_wrong_advanced_pointer_blocks(self):
  self.guard.side_effect=None;self.guard.return_value='unresolved';self.assertFalse(self.allowed())
  self.guard.return_value=None
  with patch.object(launcher,'process_exited',return_value=False):self.assertFalse(self.allowed())
  self.context['production']['one_click_repair']['action']='RESUME_EXPLICIT_BG10_IMAGE';self.save_context();self.assertFalse(self.allowed())
if __name__=='__main__':unittest.main()
