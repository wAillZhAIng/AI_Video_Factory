"""Pure isolated reservation evidence tests; no application/provider calls."""
import copy,hashlib,importlib.util,json,tempfile,unittest,struct,zlib
from pathlib import Path
P=Path(__file__).resolve().parents[1]/'app/integrations/explicit_background_retry.py'
spec=importlib.util.spec_from_file_location('explicit_retry_under_test',P);C=importlib.util.module_from_spec(spec);spec.loader.exec_module(C)
class ReservationTests(unittest.TestCase):
 def setUp(self):
  t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup);self.root=Path(t.name);self.budget=self.root/'external_budget';self.budget.mkdir()
  self.old={'family':'background','request_key':C.TASK+':old','status':'RESERVED','reserved_at':'2030-01-01T00:00:00+00:00'}
  self.new={'family':'background','request_key':C.TASK+':new','status':'RESERVED','reserved_at':'2030-01-01T00:01:00+00:00'}
  self.base={'authorization_id':'a','requests':[self.old]};self.snap=self.root/'original-ledger-snapshot.json';self.write(self.snap,self.base)
  self.request=self.root/'background_image_request.json';self.b={'original_ledger_snapshot_path':str(self.snap),'original_ledger_snapshot_sha256':hashlib.sha256(self.snap.read_bytes()).hexdigest(),'new_request_path':str(self.request),'original_reservation_authorization_id':'a','original_reservation_key':self.old['request_key'],'original_reservation_entry_sha256':C.digest(self.old),'new_reservation_authorization_id':'a','new_reservation_key':self.new['request_key'],'new_reservation_entry_sha256':C.digest(self.new)}
  self.ledger={'authorization_id':'a','requests':[self.old,self.new]};self.write(self.budget/'a.json',self.ledger)
  self.active={'id':'a','status':'APPROVED','limits':{'background':None},'limit_policy':'UNLIMITED_USER_AUTHORIZED','task_ids':[C.TASK]};self.write(self.budget/'active.json',self.active)
 @staticmethod
 def write(p,v):p.write_text(json.dumps(v))
 def test_append_valid_preserves_original(self):
  self.ledger['requests'].append({'family':'background','request_key':C.TASK+':bg11','status':'RESERVED','reserved_at':'2030-01-01T00:02:00+00:00'});self.write(self.budget/'a.json',self.ledger);C._verify_reservations(self.b,self.root,require_active=True)
 def test_original_entry_tamper_fails(self):
  self.ledger['requests'][0]['status']='FAILED';self.write(self.budget/'a.json',self.ledger)
  with self.assertRaises(ValueError):C._verify_reservations(self.b,self.root,require_active=True)
 def test_scope_revocation_fails(self):
  self.active['task_ids_by_family']={'background':['other-task']};self.write(self.budget/'active.json',self.active)
  with self.assertRaises(ValueError):C._verify_reservations(self.b,self.root,require_active=True)
  C._verify_reservations(self.b,self.root,require_active=False)
 def test_budget_scope_shapes_and_count_fail_closed(self):
  baseline=copy.deepcopy(self.active)
  for change in ({'limits':{'background':True}},{'limits':{'background':1}},{'task_ids_by_family':{'background':None}},{'scope':'COLLECTOR_PRODUCT_AND_SEMANTIC_ANALYSIS_ONLY'}):
   with self.subTest(change=change):
    self.active={**baseline,**change};self.write(self.budget/'active.json',self.active)
    with self.assertRaises(ValueError):C._verify_reservations(self.b,self.root,require_active=True)
 def test_invalid_png_stream_becomes_fail_closed_valueerror(self):
  def chunk(kind,data):return struct.pack('>I',len(data))+kind+data+struct.pack('>I',zlib.crc32(kind+data)&0xffffffff)
  png=b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',512,512,8,2,0,0,0))+chunk(b'IDAT',b'broken-zlib')+chunk(b'IEND',b'')
  with self.assertRaises(ValueError):C._png_dimensions(png)
 def test_snapshot_or_new_reservation_tamper_fails(self):
  self.ledger['requests'][1]['request_key']='other';self.write(self.budget/'a.json',self.ledger)
  with self.assertRaises(ValueError):C._verify_reservations(self.b,self.root,require_active=False)
if __name__=='__main__':unittest.main()
