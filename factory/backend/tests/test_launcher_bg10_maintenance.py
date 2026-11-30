"""UNIT_ONLY: finished 907 lookups and unrelated consumed-image evidence."""
import copy
import hashlib
import importlib.util
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

import test_launcher_finished_lookup_maintenance as finished
import test_launcher_refused_download_maintenance as base

path=Path(os.environ.get('FACTORY_STAGED_LAUNCHER',str(Path(__file__).resolve().parents[2]/'scripts/factory_launcher.py')))
spec=importlib.util.spec_from_file_location('bg10_launcher_maintenance_test',path)
launcher=importlib.util.module_from_spec(spec);spec.loader.exec_module(launcher)

class BG10MaintenanceTests(unittest.TestCase):
    def setUp(self):
        finished.FinishedLookupMaintenanceTests.setUp(self)
        self.fp='907b78c51b2f'
        new_claim=self.claim.with_name(self.proof['execution_id']+'.download-recovery-'+self.fp+'.claim.json')
        self.claim.rename(new_claim);self.claim=new_claim
        for file in (self.claim,self.diagnostic,self.directory/'rpa_response.json',self.directory/'one_click_download_repair.json'):
            value=json.loads(file.read_text());value['handler_fingerprint']=self.fp;file.write_text(json.dumps(value))
        for p in (patch.object(launcher,'ROOT',self.root),patch.object(launcher,'process_exited',return_value=True),
                  patch.object(launcher,'_late_download_maintenance_runtime',return_value=base.runtime)):
            p.start();self.addCleanup(p.stop)
        self.prior='4'*32;self.export='7'*32
        self.prior_path=self.storage/'rpa/backgrounds'/self.run['task_id']/'old-registered/BG09/background_image_request.json'
        self.export_path=self.storage/'rpa/existing_image_adoptions'/self.run['task_id']/self.export/'background_image_request.json'
        for p in (self.prior_path,self.export_path):p.parent.mkdir(parents=True,exist_ok=True);p.write_text('{}')
        self.context['production']['existing_background_adoption']={
            'status':'CONSUMED','authority':'EXPLICIT_USER_CHOICE','decision':'ADOPT_EXISTING_IMAGE',
            'binding':{'task_id':self.run['task_id'],'run_id':'old-bg09','original_execution_id':self.prior,
                       'export_execution_id':self.export,'identity':'a'*64,'export_identity':'f'*64},
            'basis':{'request_path':str(self.prior_path)},'export_request_path':str(self.export_path),
            'resolution':{'original_run_id':'old-bg09','original_execution_id':self.prior,'export_execution_id':self.export}}
        self.save_context()
        self.mapping={self.prior:{'request_path':str(self.prior_path.resolve()),'identity':'a'*64},
                      self.export:{'request_path':str(self.export_path.resolve()),'identity':'f'*64}}
        p=patch.object(base.runtime,'_reconciled_existing_ticket_requests',return_value=self.mapping)
        self.canonical=p.start();self.addCleanup(p.stop)

    def save_context(self):finished.FinishedLookupMaintenanceTests.save_context(self)
    def allowed(self):return launcher.stopped_late_download_receipt(self.run,database=self.db)

    def test_finished907_and_canonical_prior_adoption_allow_only_get_web_maintenance(self):
        before={p:p.read_bytes() for p in self.storage.rglob('*') if p.is_file()};db_sha=hashlib.sha256(self.db.read_bytes()).hexdigest()
        self.assertTrue(self.allowed());self.assertEqual(launcher.active_work(self.db),[])
        self.assertEqual(before,{p:p.read_bytes() for p in self.storage.rglob('*') if p.is_file()})
        self.assertEqual(db_sha,hashlib.sha256(self.db.read_bytes()).hexdigest())
        self.assertTrue(all(c.args==('GET','/api/v1/system/state') for c in self.client.request.call_args_list))

    def test_prior_adoption_needs_both_exact_canonical_paths_and_identities(self):
        for mapping in ({},{self.prior:self.mapping[self.prior]},
                        {**self.mapping,self.export:{'request_path':str(self.export_path),'identity':'0'*64}}):
            self.canonical.return_value=mapping;self.assertFalse(self.allowed())

    def test_pending_prior_adoption_and_wrong_scope_remain_held(self):
        baseline=copy.deepcopy(self.context)
        for field,value in (('status','PENDING_CAPTURE'),('authority','OTHER'),('decision','RETRY')):
            self.context=copy.deepcopy(baseline);self.context['production']['existing_background_adoption'][field]=value
            self.save_context();self.assertFalse(self.allowed())

    def test_refusal_must_still_be_this_bg10_finished_lookup(self):
        baseline=copy.deepcopy(self.context)
        for field,value in (('status','RUNNING'),('accepted',True),('run_id','old-bg09'),('action','OTHER')):
            self.context=copy.deepcopy(baseline);self.context['production']['one_click_repair'][field]=value
            self.save_context();self.assertFalse(self.allowed())

    def test_unreviewed_or_mismatched_fingerprint_never_allows_shutdown(self):
        for p in (self.claim,self.diagnostic,self.directory/'rpa_response.json',self.directory/'one_click_download_repair.json'):
            raw=p.read_bytes();data=json.loads(raw);data['handler_fingerprint']='0'*12;p.write_text(json.dumps(data))
            self.assertFalse(self.allowed());p.write_bytes(raw)

    def test_active_worker_and_other_unresolved_ticket_still_block(self):
        with patch.object(launcher,'process_exited',return_value=False):self.assertFalse(self.allowed())
        with patch.object(base.runtime,'unresolved_business_tickets',return_value='RPA_BUSINESS_REQUEST_UNCONFIRMED'):
            self.assertFalse(self.allowed())

    def test_one_sibling_finished_lookup_is_replayed_without_recursive_consumed_exemption(self):
        before={p:p.read_bytes() for p in self.storage.rglob('*') if p.is_file()}
        receipt={'id':'other-canonically-consumed-run','task_id':self.run['task_id']}
        self.assertTrue(launcher._other_finished_lookup_allows_web_maintenance(receipt,self.storage,self.db,base.runtime))
        self.assertEqual(before,{p:p.read_bytes() for p in self.storage.rglob('*') if p.is_file()})
        with patch.object(launcher,'process_exited',return_value=False):
            self.assertFalse(launcher._other_finished_lookup_allows_web_maintenance(receipt,self.storage,self.db,base.runtime))

    def test_sibling_requires_reviewed_finished_lookup_not_a_consumed_or_plain_unknown(self):
        receipt={'id':'other-canonically-consumed-run','task_id':self.run['task_id']}
        value=json.loads((self.directory/'rpa_response.json').read_text());value['handler_fingerprint']='unreviewed'
        (self.directory/'rpa_response.json').write_text(json.dumps(value))
        self.assertFalse(launcher._other_finished_lookup_allows_web_maintenance(receipt,self.storage,self.db,base.runtime))

    def test_advanced_current_intent_must_match_the_exact_proven_sibling(self):
        receipt={'id':'other-canonically-consumed-run','task_id':self.run['task_id']}
        intent=self.context['production']['bound_download_recovery']
        self.assertTrue(launcher._other_finished_lookup_allows_web_maintenance(receipt,self.storage,self.db,base.runtime,expected_intent=intent))
        for field,value in (('run_id','foreign'),('execution_id','0'*32),('identity','0'*64)):
            self.assertFalse(launcher._other_finished_lookup_allows_web_maintenance(receipt,self.storage,self.db,base.runtime,expected_intent={**intent,field:value}))

    def test_all_canonical_siblings_only_prove_advanced_intent_not_other_unknown_files(self):
        receipt={'id':'other-canonically-consumed-run','task_id':self.run['task_id']}
        intent=self.context['production']['bound_download_recovery']
        self.canonical.return_value={**self.mapping,self.proof['execution_id']:{'request_path':str(Path(self.proof['request_path']).resolve()),'identity':self.proof['identity']}}
        self.assertTrue(launcher._other_finished_lookup_allows_web_maintenance(receipt,self.storage,self.db,base.runtime,expected_intent=intent))
        self.assertFalse(launcher._other_finished_lookup_allows_web_maintenance(receipt,self.storage,self.db,base.runtime))

class ConsumedRetryMaintenanceTests(unittest.TestCase):
    def setUp(self):
        BG10MaintenanceTests.setUp(self)
        self.new_exec='6'*32
        self.new_path=self.storage/'rpa/approved_background_retries'/self.run['task_id']/'once-key'/self.new_exec/'background_image_request.json'
        self.new_path.parent.mkdir(parents=True);self.new_path.write_text('{}')
        self.context['production']['explicit_background_retry']={'status':'CONSUMED','binding':{
            'task_id':self.run['task_id'],'original_run_id':self.run['id'],
            'original_execution_id':self.proof['execution_id'],'new_execution_id':self.new_exec,'new_run_id':'new-bg10',
            'new_request_path':str(self.new_path),'new_identity':self.proof['identity']}}
        self.context['production']['one_click_repair'].update(action='RESUME_EXPLICIT_BACKGROUND_RETRY',status='QUEUED',accepted=True)
        self.save_context()
        import sqlite3
        with sqlite3.connect(self.db) as db:self.fixture.insert(db,{**self.run,'id':'new-bg10','status':'success','error_code':None})
        self.retry_pair={self.proof['execution_id']:{'request_path':str(Path(self.proof['request_path']).resolve()),'identity':self.proof['identity']},
                         self.new_exec:{'request_path':str(self.new_path.resolve()),'identity':self.proof['identity']}}
        p=patch.object(base.runtime,'_reconciled_explicit_retry_ticket_requests',return_value=self.retry_pair,create=True)
        self.retry_canonical=p.start();self.addCleanup(p.stop)
        p=patch.object(base.runtime,'unresolved_business_tickets',return_value=None)
        self.queue_guard=p.start();self.addCleanup(p.stop)

    def save_context(self):BG10MaintenanceTests.save_context(self)
    def allowed(self):return BG10MaintenanceTests.allowed(self)

    def test_only_consumed_retry_pair_removes_original_stop_hold_without_any_sdk(self):
        before={p:p.read_bytes() for p in self.storage.rglob('*') if p.is_file()};db_sha=hashlib.sha256(self.db.read_bytes()).hexdigest()
        self.client.request.side_effect=AssertionError('canonical maintenance does not call SDK')
        self.assertTrue(self.allowed());self.assertEqual(launcher.active_work(self.db),[])
        self.assertEqual(before,{p:p.read_bytes() for p in self.storage.rglob('*') if p.is_file()})
        self.assertEqual(db_sha,hashlib.sha256(self.db.read_bytes()).hexdigest())

    def test_authorized_pending_and_unknown_retry_never_permit_maintenance(self):
        for status in ('AUTHORIZED','PENDING','UNKNOWN'):
            self.context['production']['explicit_background_retry']['status']=status;self.save_context()
            self.assertFalse(self.allowed())

    def test_incomplete_foreign_pair_or_another_ticket_remains_held(self):
        for pair in ({},{self.proof['execution_id']:self.retry_pair[self.proof['execution_id']]},
                     {**self.retry_pair,self.proof['execution_id']:{'request_path':str(self.new_path),'identity':self.proof['identity']}}):
            self.retry_canonical.return_value=pair;self.assertFalse(self.allowed())
        self.retry_canonical.return_value=self.retry_pair;self.queue_guard.return_value='RPA_BUSINESS_REQUEST_UNCONFIRMED'
        self.assertFalse(self.allowed())

    def test_new_map_must_match_exact_binding_path_and_identity(self):
        for changed in ({'request_path':str(self.prior_path),'identity':self.proof['identity']},
                        {'request_path':str(self.new_path),'identity':'0'*64}):
            self.retry_canonical.return_value={**self.retry_pair,self.new_exec:changed};self.assertFalse(self.allowed())

    def test_missing_or_unknown_new_run_is_never_a_completed_retry(self):
        import sqlite3
        with sqlite3.connect(self.db) as db:db.execute('UPDATE processing_runs SET status=?,error_code=? WHERE id=?',('waiting_review','UNKNOWN_EXTERNAL_REQUEST','new-bg10'))
        self.assertFalse(self.allowed())
        with sqlite3.connect(self.db) as db:db.execute('DELETE FROM processing_runs WHERE id=?',('new-bg10',))
        self.assertFalse(self.allowed())

    def test_wrong_original_binding_and_live_worker_remain_held(self):
        self.context['production']['explicit_background_retry']['binding']['original_run_id']='foreign';self.save_context()
        self.assertFalse(self.allowed())
        self.context['production']['explicit_background_retry']['binding']['original_run_id']=self.run['id'];self.save_context()
        with patch.object(launcher,'process_exited',return_value=False):self.assertFalse(self.allowed())

if __name__=='__main__':unittest.main()
