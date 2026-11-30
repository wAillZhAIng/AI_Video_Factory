"""UNIT_ONLY: Web maintenance observes exact zero-send local preflight failure."""
import copy,hashlib,json,sqlite3,unittest
from unittest.mock import patch
import test_launcher_bg10_maintenance as base
launcher=base.launcher

class ZeroSubmitMaintenanceTests(unittest.TestCase):
    def setUp(self):
        base.BG10MaintenanceTests.setUp(self)
        self.new={**self.run,'id':'new-zero-bg10','pid':None,'exit_code':None,'status':'waiting_review'}
        self.new_path=self.storage/'rpa/approved_background_retries'/self.run['task_id']/('a'*64)/('b'*32)/'background_image_request.json'
        self.new_path.parent.mkdir(parents=True);self.new_path.write_text('{}')
        self.zero={'policy':'bg10-same-claim-sqlite-preflight-resume-v1','run_id':self.new['id'],'task_id':self.run['task_id'],'execution_id':'b'*32,
            'request_path':str(self.new_path),'identity':self.proof['identity'],
            'binding':{'new_run_id':self.new['id'],'new_execution_id':'b'*32,'new_request_path':str(self.new_path),
                'new_identity':self.proof['identity'],'original_run_id':self.run['id'],
                'original_execution_id':self.proof['execution_id'],'original_request_path':self.proof['request_path'],
                'original_identity':self.proof['identity']}}
        self.snapshot=self.new_path.parent/'original-ledger-snapshot.json'
        self.snapshot.write_bytes(b'ledger-before-authorized-append')
        self.snapshot_sha=hashlib.sha256(self.snapshot.read_bytes()).hexdigest()
        self.zero['binding'].update(original_reservation_key=self.proof['reservation_key'],
            original_reservation_authorization_id=self.proof['reservation_authorization_id'],
            original_ledger_snapshot_path=str(self.snapshot),original_ledger_snapshot_sha256=self.snapshot_sha)
        for f in (self.directory/'one_click_download_repair.json',self.directory/'late_bound_download_intent.json'):
            value=json.loads(f.read_text());value['reservation_ledger_sha256']=self.snapshot_sha;f.write_text(json.dumps(value))
        self.context['production']['one_click_repair']={'action':'RETRY_EXPLICIT_BG10_ONCE',
            'run_id':self.new['id'],'stage':'background','status':'PENDING_SUBMISSION','accepted':True}
        self.save_context()
        with sqlite3.connect(self.db) as db:self.fixture.insert(db,self.new)
        p=patch.object(base.base.runtime,'_zero_submit_preflight_maintenance',return_value=self.zero,create=True)
        self.zero_loader=p.start();self.addCleanup(p.stop)
        def guard(storage,**kw):
            if (kw.get('allowed_system_presubmit') or {}).get('execution_id')==self.proof['execution_id'] and kw.get('allowed_zero_submit_maintenance')==self.zero:return None
            return 'RPA_BUSINESS_REQUEST_UNCONFIRMED'
        p=patch.object(base.base.runtime,'unresolved_business_tickets',side_effect=guard)
        self.guard=p.start();self.addCleanup(p.stop)

    def save_context(self):base.BG10MaintenanceTests.save_context(self)
    def allowed(self):return launcher.stopped_zero_submit_preflight_receipt(self.new,database=self.db)

    def test_exact_zero_local_failure_plus_finished_originals_permits_readonly_web_maintenance(self):
        before={p:p.read_bytes() for p in self.storage.rglob('*') if p.is_file()};digest=hashlib.sha256(self.db.read_bytes()).hexdigest()
        self.assertTrue(self.allowed());self.assertTrue(launcher.stopped_late_download_receipt(self.run,database=self.db))
        self.assertEqual(launcher.active_work(self.db),[])
        self.assertEqual(before,{p:p.read_bytes() for p in self.storage.rglob('*') if p.is_file()})
        self.assertEqual(digest,hashlib.sha256(self.db.read_bytes()).hexdigest())
        self.assertTrue(all(call.args==('GET','/api/v1/system/state') for call in self.client.request.call_args_list))

    def test_no_zero_proof_or_partial_foreign_binding_blocks(self):
        self.zero_loader.return_value=None;self.assertFalse(self.allowed())
        for field in ('new_run_id','new_execution_id','new_request_path','new_identity'):
            bad=copy.deepcopy(self.zero);bad['binding'][field]='foreign';self.zero_loader.return_value=bad
            self.assertFalse(self.allowed())

    def test_any_sent_or_active_or_unverifiable_new_receipt_stays_blocked(self):
        for field,value in [('pid',1234),('exit_code',0),('finished_at',None),('status','running'),('provider','other')]:
            with self.subTest(field=field):self.assertFalse(launcher.stopped_zero_submit_preflight_receipt({**self.new,field:value},database=self.db))
        with sqlite3.connect(self.db) as db:db.execute('UPDATE processing_runs SET status=? WHERE id=?',('running',self.new['id']))
        self.assertFalse(self.allowed())

    def test_other_active_worker_and_unresolved_files_stay_held(self):
        with sqlite3.connect(self.db) as db:self.fixture.insert(db,{**self.run,'id':'another-active','status':'running','error_code':None})
        self.assertFalse(self.allowed())
        with sqlite3.connect(self.db) as db:db.execute('DELETE FROM processing_runs WHERE id=?',('another-active',))
        self.guard.side_effect=None;self.guard.return_value='unresolved';self.assertFalse(self.allowed())

    def test_original_worker_live_or_terminal_lookup_unverified_stays_held(self):
        with patch.object(launcher,'process_exited',return_value=False):self.assertFalse(self.allowed())
        data=json.loads((self.directory/'rpa_response.json').read_text());data['handler_fingerprint']='unreviewed'
        (self.directory/'rpa_response.json').write_text(json.dumps(data));self.assertFalse(self.allowed())

    def test_historical_whole_ledger_hash_bridge_requires_intact_exact_snapshot(self):
        self.assertTrue(self.allowed())
        self.snapshot.write_bytes(b'changed-snapshot');self.assertFalse(self.allowed())

    def test_original_ui_pointer_needs_exact_new_run_and_local_zero_binding(self):
        original=copy.deepcopy(self.context)
        for field,value in [('run_id','foreign'),('action','OTHER'),('accepted',False),('status','UNKNOWN')]:
            self.context=copy.deepcopy(original);self.context['production']['one_click_repair'][field]=value
            self.save_context();self.assertFalse(self.allowed())

if __name__=='__main__':unittest.main()
