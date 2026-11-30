"""Isolated fixtures: terminal lookup permits only web service maintenance."""
import hashlib
import json
from unittest.mock import patch
import unittest

import test_launcher_refused_download_maintenance as base


class FinishedLookupMaintenanceTests(unittest.TestCase):
    def setUp(self):
        base.RefusedDownloadMaintenanceTests.setUp(self)
        self.fp='6eb4a7f54926'
        self.claim=self.fixture.fixture.queue/(self.proof['execution_id']+'.download-recovery-'+self.fp+'.claim.json')
        self.claim.write_text(json.dumps({'identity':self.proof['identity'],'execution_id':self.proof['execution_id'],
            'request_path':str(self.fixture.fixture.request_path),'action':'resume_download_only',
            'handler_fingerprint':self.fp,'paid_requests':0,'budget_reservation_reused':True,'claimed_at':100}))
        self.diagnostic=self.directory/'rpa_dom_diagnostic_101.json'
        self.diagnostic.write_text(json.dumps({'identity':self.proof['identity'],'execution_id':self.proof['execution_id'],
            'handler_fingerprint':self.fp,'paid_requests':0,'bound_image_count':0,'inspected_at':101}))
        response={'identity':self.proof['identity'],'execution_id':self.proof['execution_id'],'status':'failed',
            'recovery':'download_only','handler_fingerprint':self.fp,'paid_requests':0,
            'error':'FACTORY_RPA_IMAGE_IDENTITY_UNCONFIRMED: 只读诊断='+str(self.diagnostic)}
        (self.directory/'rpa_response.json').write_text(json.dumps(response))
        permit=self.directory/'one_click_download_repair.json';value=json.loads(permit.read_text())
        value['handler_fingerprint']=self.fp;permit.write_text(json.dumps(value))
        self.context['production']['one_click_repair']={**self.refusal,'error_code':'UNKNOWN_EXTERNAL_REQUEST','status':'WAITING_MANUAL'}
        self.save_context()
        self.client.request.return_value={'loggedIn':True,'task':{'running':{'status':'running','taskId':'owned'},'queueLength':0}}
        self.accepted=patch.object(base.runtime,'_accepted_empty_name_consumer',return_value={'task_id':'owned'})
        self.accepted_mock=self.accepted.start();self.addCleanup(self.accepted.stop)

    def save_context(self):
        base.RefusedDownloadMaintenanceTests.save_context(self)

    def allowed(self):
        return base.RefusedDownloadMaintenanceTests.allowed(self)

    def test_finished_lookup_preserves_all_bytes_and_only_reads_official_state(self):
        before={p:p.read_bytes() for p in self.storage.rglob('*') if p.is_file()}
        db_before=hashlib.sha256(self.db.read_bytes()).hexdigest()
        self.assertTrue(self.allowed());self.assertEqual(base.base.launcher.active_work(self.db),[])
        self.assertEqual(before,{p:p.read_bytes() for p in self.storage.rglob('*') if p.is_file()})
        self.assertEqual(db_before,hashlib.sha256(self.db.read_bytes()).hexdigest())
        self.assertTrue(all(c.args==('GET','/api/v1/system/state') for c in self.client.request.call_args_list))

    def test_foreign_or_queued_or_unverified_consumer_still_blocks(self):
        for running,queue in ((None,0),({},0),({'status':'queued'},0),({'status':'running'},1),({'status':'running'},False)):
            self.client.request.return_value={'loggedIn':True,'task':{'running':running,'queueLength':queue}}
            self.assertFalse(self.allowed())
        self.client.request.return_value={'loggedIn':True,'task':{'running':{'status':'running'},'queueLength':0}}
        self.accepted_mock.return_value=None;self.assertFalse(self.allowed())

    def test_unfinished_or_changed_claim_diagnostic_and_image_are_not_finished(self):
        for path,field,value in ((self.claim,'action','generate'),(self.claim,'paid_requests',False),
                (self.claim,'budget_reservation_reused',False),(self.claim,'handler_fingerprint','new'),
                (self.diagnostic,'bound_image_count',1),(self.diagnostic,'inspected_at',99),
                (self.diagnostic,'identity','foreign')):
            original=path.read_bytes();record=json.loads(original);record[field]=value;path.write_text(json.dumps(record))
            self.assertFalse(self.allowed(),field);path.write_bytes(original)
        image=self.directory/'background.png';image.write_bytes(b'image');self.assertFalse(self.allowed());image.unlink()
        extra=self.claim.with_name(self.proof['execution_id']+'.download-recovery-new.claim.json')
        extra.write_text('{}');self.assertFalse(self.allowed())

    def test_pending_adoption_or_other_unknown_task_cannot_be_maintained(self):
        self.context['production']['existing_background_adoption']={'status':'PENDING_CAPTURE'};self.save_context()
        self.assertFalse(self.allowed())
        self.context['production'].pop('existing_background_adoption');self.save_context()
        import sqlite3
        with sqlite3.connect(self.db) as c:self.fixture.insert(c,{**self.run,'id':'foreign','provider':'PaidVisionProvider'})
        self.assertTrue(base.base.launcher.active_work(self.db))

    def install_finished_adoption(self):
        binding={**self.binding,**{k:self.proof[k] for k in base.base.late_fixtures.desktop.LATE_DOWNLOAD_PROOF_KEYS},
            'original_execution_id':self.proof['execution_id'],'export_execution_id':'8'*32,
            'task_id':self.run['task_id'],'run_id':self.run['id'],'prompt_id':self.proof['prompt_id']}
        directory=self.storage/'rpa/existing_image_adoptions'/self.run['task_id']/binding['export_execution_id']
        directory.mkdir(parents=True);(directory/'background_image_request.json').write_text('{}')
        handler='907b78c51b2f1045cd4ef0b5574153710a47592a81400ae23f28a299707fabee'
        self.exported={'status':'READY','paid_requests':0,'capture_handler_sha256':handler}
        self.exported_path=directory/'rpa_response.json';self.exported_path.write_text(json.dumps(self.exported))
        record={'status':'PENDING_CAPTURE','decision':'ADOPT_EXISTING_IMAGE','authority':'EXPLICIT_USER_CHOICE',
            'verification_error':'EXISTING_BACKGROUND_VALIDATION_FAILED','binding':binding,
            'export_request_path':str(directory/'background_image_request.json'),'capture_handler_sha256':handler}
        self.context['production']['existing_background_adoption']=record
        self.context['production']['one_click_repair']={'action':'ADOPT_EXISTING_BACKGROUND','run_id':self.run['id'],
            'stage':'background','status':'WAITING_CAPTURE','accepted':True}
        self.save_context()
        self.completed_patch=patch.object(base.runtime,'_completed_adoption_ticket_requests',return_value={'verified':'pair'})
        self.completed=self.completed_patch.start();self.addCleanup(self.completed_patch.stop)
        self.tickets_patch=patch.object(base.runtime,'unresolved_business_tickets',return_value=None)
        self.tickets=self.tickets_patch.start();self.addCleanup(self.tickets_patch.stop)

    def test_verified_finished_capture_with_local_validation_hold_allows_only_web_maintenance(self):
        self.install_finished_adoption()
        before={p:p.read_bytes() for p in self.storage.rglob('*') if p.is_file()}
        db_before=hashlib.sha256(self.db.read_bytes()).hexdigest()
        self.assertTrue(self.allowed());self.assertTrue(self.completed.called)
        expected=self.completed.call_args.args[1]
        self.assertEqual(expected['binding'],self.context['production']['existing_background_adoption']['binding'])
        self.assertEqual(expected['export_response'],self.exported)
        self.assertIn('allowed_completed_adoption',self.tickets.call_args.kwargs)
        self.assertEqual(before,{p:p.read_bytes() for p in self.storage.rglob('*') if p.is_file()})
        self.assertEqual(db_before,hashlib.sha256(self.db.read_bytes()).hexdigest())
        self.assertTrue(all(c.args==('GET','/api/v1/system/state') for c in self.client.request.call_args_list))

    def test_inflight_or_changed_capture_is_never_a_maintenance_exception(self):
        self.install_finished_adoption()
        for changes in ({'status':'UNKNOWN'},{'paid_requests':1},{'paid_requests':False},{'capture_handler_sha256':'0'*64}):
            self.exported_path.write_text(json.dumps({**self.exported,**changes}));self.assertFalse(self.allowed())
        self.exported_path.write_text(json.dumps(self.exported))
        self.context['production']['existing_background_adoption'].pop('verification_error');self.save_context()
        self.assertFalse(self.allowed())

    def test_finished_capture_still_requires_complete_proof_and_no_other_ticket(self):
        self.install_finished_adoption();self.completed.return_value=None;self.assertFalse(self.allowed())
        self.completed.return_value={'verified':'pair'};self.tickets.return_value='RPA_BUSINESS_REQUEST_UNCONFIRMED'
        self.assertFalse(self.allowed())


if __name__=='__main__':unittest.main()
