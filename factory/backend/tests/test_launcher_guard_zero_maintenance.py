"""UNIT_ONLY: a second exact zero guard proof can explain an advanced receipt."""
import unittest
import test_launcher_zero_submit_maintenance as base
launcher=base.launcher
class GuardZeroMaintenanceTests(unittest.TestCase):
 setUp=base.ZeroSubmitMaintenanceTests.setUp
 save_context=base.ZeroSubmitMaintenanceTests.save_context
 allowed=base.ZeroSubmitMaintenanceTests.allowed
 def prepare(self):
  self.zero['policy']='bg10-same-claim-canonical-lock-guard-resume-v1'
  self.context['production']['one_click_repair']['action']='RESUME_EXPLICIT_BG10_PREFLIGHT';self.save_context()
 def test_precise_guard_zero_chain_accounts_for_previous_same_run_preflight_repair(self):
  self.prepare();self.assertTrue(self.allowed());self.assertEqual(launcher.active_work(self.db),[])
 def test_another_policy_does_not_explain_previous_repair_pointer(self):
  self.prepare();self.zero['policy']='arbitrary-zero';self.assertFalse(self.allowed())
 def test_no_guard_zero_evidence_and_other_action_still_block(self):
  self.prepare();self.zero_loader.return_value=None;self.assertFalse(self.allowed())
  self.zero_loader.return_value=self.zero
  self.context['production']['one_click_repair']['action']='RESUME_EXPLICIT_BG10_GUARD';self.save_context();self.assertFalse(self.allowed())
if __name__=='__main__':unittest.main()
