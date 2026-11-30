"""Pure queue maintenance exclusion, never a send/start permission."""
import json,unittest
from pathlib import Path
from unittest.mock import patch
import test_approved_background_retry_runtime as runtime_tests
H,R=runtime_tests.H,runtime_tests.R
class ZeroMaintenanceTests(unittest.TestCase):
 setUp=runtime_tests.RetryRuntimeTests.setUp
 def prepare(self):
  self.proof={'task_id':'task','run_id':'newrun','execution_id':self.new,'identity':self.identity,'request_path':str(self.newpath),'binding':self.b,'response_sha256':'f'*64}
  self.lookup={'request_path':str(self.oldpath),'execution_id':self.old,'identity':self.identity,'lookup_only':True,'late_bound_image_recovery':True}
  patches=[patch.object(R,'_zero_submit_preflight_maintenance',return_value=self.proof),patch.object(H,'read_request',return_value=(self.oldpath,json.loads(self.oldpath.read_text()))),patch.object(H,'submitted_window_image_failure',return_value=False),patch.object(H,'submitted_multiple_image_failure',return_value=False),patch.object(H,'download_repair_permitted',return_value=False),patch.object(R,'_verified_late_download_recovery',return_value=self.lookup)]
  for p in patches:p.start();self.addCleanup(p.stop)
 def check(self,**kwargs):return R.unresolved_business_tickets(self.storage,allowed_system_presubmit=self.lookup,require_recovery_permit=False,**kwargs)
 def test_only_explicit_maintenance_plus_original_lookup_excludes_exact_zero_new_ticket(self):
  self.prepare();self.assertEqual(self.check(),'RPA_BUSINESS_REQUEST_UNCONFIRMED')
  self.assertIsNone(self.check(allowed_zero_submit_maintenance=self.proof))
  self.assertEqual(R.unresolved_business_tickets(self.storage),'RPA_BUSINESS_REQUEST_UNCONFIRMED')
 def test_forged_or_changed_proof_never_allows_maintenance(self):
  self.prepare();self.assertEqual(self.check(allowed_zero_submit_maintenance=dict(self.proof,response_sha256='0'*64)),'RPA_BUSINESS_REQUEST_UNCONFIRMED')
 def test_other_unknown_remains_and_maintenance_cannot_be_used_as_sender_permission(self):
  self.prepare();self.assertEqual(self.check(allowed_zero_submit_maintenance=self.proof,allowed_explicit_retry={'binding':self.b}),'RPA_BUSINESS_REQUEST_UNCONFIRMED')
  e='e'*32;p=self.storage/'rpa/backgrounds/other/BG11/background_image_request.json';p.parent.mkdir(parents=True);p.write_text(json.dumps({'execution_id':e,'identity':self.identity}));(self.queue/(e+'.json')).write_text(json.dumps({'execution_id':e,'identity':self.identity,'request_path':str(p)}))
  self.assertEqual(self.check(allowed_zero_submit_maintenance=self.proof),'RPA_BUSINESS_REQUEST_UNCONFIRMED')
 def test_authorized_phase_is_separate_from_maintenance_and_sender(self):
  self.prepare()
  def actual(storage,task_id,**kwargs):return self.proof if kwargs.get('_authorized') else None
  with patch.object(R,'_zero_submit_preflight_maintenance',side_effect=actual):
   self.assertEqual(self.check(allowed_zero_submit_maintenance=self.proof),'RPA_BUSINESS_REQUEST_UNCONFIRMED')
   self.assertIsNone(self.check(allowed_authorized_preflight=self.proof))
   self.assertEqual(self.check(allowed_authorized_preflight=self.proof,allowed_zero_submit_maintenance=self.proof),'RPA_BUSINESS_REQUEST_UNCONFIRMED')
   self.assertEqual(self.check(allowed_authorized_preflight=self.proof,allowed_explicit_retry={'binding':self.b}),'RPA_BUSINESS_REQUEST_UNCONFIRMED')
if __name__=='__main__':unittest.main()
