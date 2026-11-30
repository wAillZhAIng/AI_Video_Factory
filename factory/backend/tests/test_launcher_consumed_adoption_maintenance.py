"""Only a canonical consumed adoption removes its original stop hold."""
import copy
import hashlib
import json
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch

import test_launcher_finished_lookup_maintenance as finished
import test_launcher_late_download as original
from app.integrations import shadowbot_runtime_repair as runtime

launcher=original.launcher


class ConsumedAdoptionMaintenanceTests(unittest.TestCase):
    def setUp(self):
        finished.FinishedLookupMaintenanceTests.setUp(self)
        self.export='8'*32;self.confirmation='confirmed-adoption'
        self.capture=self.storage/'rpa/existing_image_adoptions'/self.run['task_id']/self.export
        self.capture.mkdir(parents=True)
        self.export_request=self.capture/'background_image_request.json';self.export_request.write_text('{}')
        binding={**self.binding,'original_execution_id':self.proof['execution_id'],
            'export_execution_id':self.export,'export_identity':'f'*64,'confirmation_id':self.confirmation}
        self.context['production']['bound_download_recovery'].update(status='SUPERSEDED_BY_MANUAL_ADOPTION',confirmation_id=self.confirmation)
        self.context['production']['existing_background_adoption']={'status':'CONSUMED','authority':'EXPLICIT_USER_CHOICE',
            'decision':'ADOPT_EXISTING_IMAGE','confirmation_id':self.confirmation,'binding':binding,
            'export_request_path':str(self.export_request),'basis':{'request_path':self.proof['request_path']},
            'resolution':{'original_run_id':self.run['id'],'original_execution_id':self.proof['execution_id'],
                'export_execution_id':self.export,'image_asset_id':'registered-background','adoption_key':'c'*64}}
        self.save_context()
        with sqlite3.connect(self.db) as db:db.execute("UPDATE tasks SET status='COMPLETED',current_stage='final'")
        self.pair={self.proof['execution_id']:{'request_path':str(Path(self.proof['request_path']).resolve()),'identity':self.proof['identity']},
            self.export:{'request_path':str(self.export_request.resolve()),'identity':'f'*64}}
        p=patch.object(runtime,'_reconciled_existing_ticket_requests',return_value=self.pair)
        self.canonical=p.start();self.addCleanup(p.stop)
        p=patch.object(runtime,'unresolved_business_tickets',return_value=None)
        self.queue_guard=p.start();self.addCleanup(p.stop)

    def save_context(self):finished.FinishedLookupMaintenanceTests.save_context(self)
    def allowed(self):return finished.FinishedLookupMaintenanceTests.allowed(self)

    def test_consumed_original_receipt_allows_only_web_maintenance_without_mutation_or_sdk(self):
        before={p:p.read_bytes() for p in self.storage.rglob('*') if p.is_file()};db_sha=hashlib.sha256(self.db.read_bytes()).hexdigest()
        self.client.request.side_effect=AssertionError('consumed canonical maintenance never calls SDK')
        self.assertTrue(self.allowed());self.assertEqual(launcher.active_work(self.db),[])
        self.assertTrue(self.canonical.called);self.queue_guard.assert_called_with(self.storage.resolve())
        self.assertEqual(before,{p:p.read_bytes() for p in self.storage.rglob('*') if p.is_file()})
        self.assertEqual(db_sha,hashlib.sha256(self.db.read_bytes()).hexdigest())

    def test_missing_or_foreign_canonical_pair_or_other_ticket_remains_a_stop_hold(self):
        for mapping in ({},{self.proof['execution_id']:self.pair[self.proof['execution_id']]},
                {**self.pair,self.proof['execution_id']:{'request_path':str(self.export_request),'identity':self.proof['identity']}},
                {**self.pair,self.export:{'request_path':str(self.export_request),'identity':'0'*64}}):
            with self.subTest(mapping=mapping):
                self.canonical.return_value=mapping;self.assertFalse(self.allowed())
        self.canonical.return_value=self.pair;self.queue_guard.return_value='RPA_BUSINESS_REQUEST_UNCONFIRMED'
        self.assertFalse(self.allowed())

    def test_wrong_record_original_run_confirmation_and_claim_or_live_worker_are_not_exempt(self):
        baseline=copy.deepcopy(self.context)
        mutations=(
            lambda p:p['existing_background_adoption'].update(status='PENDING_CAPTURE'),
            lambda p:p['existing_background_adoption']['binding'].update(run_id='other'),
            lambda p:p['existing_background_adoption']['resolution'].update(original_run_id='other'),
            lambda p:p['bound_download_recovery'].update(status='PENDING'),
            lambda p:p['bound_download_recovery'].update(confirmation_id='other'),
        )
        for mutation in mutations:
            self.context=copy.deepcopy(baseline);mutation(self.context['production']);self.save_context();self.assertFalse(self.allowed())
        self.context=baseline;self.save_context()
        extra=self.claim.with_name(self.proof['execution_id']+'.download-recovery-000000000000.claim.json')
        extra.write_text('{}');self.assertFalse(self.allowed());extra.unlink()
        with patch.object(launcher,'process_exited',return_value=False):self.assertFalse(self.allowed())

    def test_other_active_database_work_and_unknown_receipt_still_block_stop(self):
        with sqlite3.connect(self.db) as db:
            self.fixture.insert(db,{**self.run,'id':'new-active','status':'running','error_code':None})
        self.assertFalse(self.allowed());self.assertTrue(launcher.active_work(self.db))
        with sqlite3.connect(self.db) as db:
            db.execute('DELETE FROM processing_runs WHERE id=?',('new-active',))
            self.fixture.insert(db,{**self.run,'id':'foreign-unknown','provider':'PaidVisionProvider'})
        self.assertTrue(launcher.active_work(self.db))

    def test_later_legal_ledger_append_does_not_require_old_whole_ledger_hash(self):
        ledger=self.fixture.fixture.ledger
        data=json.loads(ledger.read_text());data['requests'].append({'family':'background','request_key':'UNIT_ONLY:BG10','status':'RESERVED'})
        ledger.write_text(json.dumps(data));self.assertTrue(self.allowed())


class CanonicalConsumedMaintenanceTests(unittest.TestCase):
    def setUp(self):
        from test_runtime_adoption_canonical import CanonicalRuntimeAdoptionTests
        self.fixture=CanonicalRuntimeAdoptionTests('runTest');self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        f=self.fixture;b=f.f.binding;production=f.task['context']['production']
        production['bound_download_recovery']={'status':'SUPERSEDED_BY_MANUAL_ADOPTION','run_id':b['run_id'],
            'execution_id':b['original_execution_id'],'identity':b['identity'],'confirmation_id':b['confirmation_id']}
        f.task.update(status='COMPLETED',current_stage='quality')
        f.state['batches'][0]['status']='COMPLETED_WITH_ERRORS'
        self.receipt=f.state['runs'][0]
        self.receipt.update(exit_code=2,pid=999999,finished_at='2030-01-01T00:00:00Z',stdout_log_path=str(f.root/'original/logs/stdout.log'))
        f.persist()
        for p in (patch.object(launcher,'ROOT',f.root),patch.object(launcher,'_late_download_maintenance_runtime',return_value=runtime),
                  patch.object(runtime,'ShadowbotLocalClient',side_effect=AssertionError('SDK forbidden'))):
            p.start();self.addCleanup(p.stop)

    def allowed(self):
        f=self.fixture
        return launcher._consumed_existing_image_maintenance(self.receipt,f.root,f.f.old_file,f.original,database=f.db)

    def test_real_sqlite_ack_capture_registered_image_and_approvals_allow_readonly_maintenance(self):
        f=self.fixture
        before={p:p.read_bytes() for p in f.root.rglob('*') if p.is_file()}
        self.assertTrue(self.allowed())
        self.assertEqual(before,{p:p.read_bytes() for p in f.root.rglob('*') if p.is_file()})

    def test_real_canonical_replay_accepts_new_reservation_but_rejects_old_entry_or_image_change(self):
        f=self.fixture;ledger=json.loads(f.f.ledger.read_text())
        ledger['requests'].append({'family':'background','request_key':'task-1:key:BG10','status':'RESERVED','reserved_at':'2030-01-01T02:00:00Z'})
        f.f.ledger.write_text(json.dumps(ledger));self.assertTrue(self.allowed())
        live=f.f.ledger.read_bytes();ledger['requests'][0]['status']='FAILED';f.f.ledger.write_text(json.dumps(ledger))
        self.assertFalse(self.allowed());f.f.ledger.write_bytes(live)
        f.f.image.write_bytes(b'tampered PNG');self.assertFalse(self.allowed())


if __name__=='__main__':unittest.main()
