import json,unittest
from unittest.mock import patch
import test_approved_background_retry_runtime as fixture
H,R=fixture.H,fixture.R
class ReadonlyImageRuntimeTests(unittest.TestCase):
 setUp=fixture.RetryRuntimeTests.setUp
 def prepare(self):
  (self.newpath.parent/'submission_once.json').write_text('{"existing_send":1}')
  p=patch.object(H,'_image_recovery_permission',return_value=(self.newpath,json.loads(self.newpath.read_text()),self.b,{}));p.start();self.addCleanup(p.stop)
 def test_existing_send_can_only_use_explicit_readonly_scope(self):
  self.prepare();self.assertEqual(R.unresolved_business_tickets(self.storage),'RPA_BUSINESS_REQUEST_UNCONFIRMED')
  self.assertIsNone(R.unresolved_business_tickets(self.storage,allowed_image_recovery={'binding':self.b}))
  self.assertEqual(R.unresolved_business_tickets(self.storage,allowed_image_recovery={'binding':self.b},allowed_explicit_retry={'binding':self.b}),'RPA_BUSINESS_REQUEST_UNCONFIRMED')
 def test_new_unknown_still_holds_and_other_ticket_never_waived(self):
  self.prepare();(self.newpath.parent/'rpa_response.json').write_text(json.dumps({'status':'UNKNOWN'}))
  self.assertEqual(R.unresolved_business_tickets(self.storage,allowed_image_recovery={'binding':self.b}),'RPA_BUSINESS_REQUEST_UNCONFIRMED')
  (self.newpath.parent/'rpa_response.json').unlink();e='e'*32;p=self.storage/'rpa/backgrounds/other/BG11/background_image_request.json';p.parent.mkdir(parents=True);p.write_text(json.dumps({'execution_id':e,'identity':self.identity}));(self.queue/(e+'.json')).write_text(json.dumps({'execution_id':e,'identity':self.identity,'request_path':str(p)}))
  self.assertEqual(R.unresolved_business_tickets(self.storage,allowed_image_recovery={'binding':self.b}),'RPA_BUSINESS_REQUEST_UNCONFIRMED')
if __name__=='__main__':unittest.main()
