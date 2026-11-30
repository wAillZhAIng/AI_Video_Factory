"""UNIT_ONLY stopping web services does not resolve an ACKed external result."""
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import sqlite3
import unittest
from unittest.mock import patch

import test_late_bound_download as late_fixtures

SCRIPT = Path(__file__).resolve().parents[2]/'scripts/factory_launcher.py'
HANDLER = SCRIPT.parents[1]/'backend/app/integrations/factory_shadowbot_chatgpt.py'
spec = importlib.util.spec_from_file_location('factory_launcher_late_test', SCRIPT)
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)


class LauncherLateDownloadTests(unittest.TestCase):
    def setUp(self):
        self.fixture = late_fixtures.LateBoundDownloadTests('runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        original = self.fixture.fixture
        self.root, self.storage = original.root, original.storage
        handler = self.root/'backend/app/integrations/factory_shadowbot_chatgpt.py'
        handler.parent.mkdir(parents=True)
        shutil.copy2(HANDLER, handler)
        config = self.root/'config/launcher.local.json'
        config.parent.mkdir()
        config.write_text(json.dumps({'storage_root': 'storage'}))
        self.run = {**original.run, 'task_id': 'unit-task', 'status': 'waiting_review',
            'error_code': 'UNKNOWN_EXTERNAL_REQUEST', 'exit_code': 0,
            'finished_at': '2026-11-02T03:13:20Z', 'pid': 23456}
        self.directory = Path(self.run['stdout_log_path']).parent.parent
        self.context_path = self.directory/'context.json'
        self.result = {'task_id': 'unit-task', 'context_id': original.context['context_id'],
            'stage': 'background', 'mode': 'REAL', 'provider': 'video_auto.background',
            'status': 'WAITING_REVIEW', 'error_code': 'UNKNOWN_EXTERNAL_REQUEST',
            'error_message': 'chatgpt_image_timeout: original submission preserved', 'assets': []}
        self.result_path = self.directory/'result.json'
        self.result_path.write_text(json.dumps(self.result))
        self.database = self.root/'isolated.db'
        with sqlite3.connect(self.database) as db:
            db.execute('CREATE TABLE processing_runs (id TEXT, task_id TEXT, status TEXT, stage TEXT, provider TEXT, error_code TEXT, exit_code INTEGER, finished_at TEXT, pid INTEGER, stdout_log_path TEXT)')
            self.insert(db, self.run)
        for patcher in (patch.object(launcher, 'ROOT', self.root),
                        patch.object(launcher, 'process_exited', return_value=True)):
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def insert(db, run):
        fields = ('id','task_id','status','stage','provider','error_code','exit_code','finished_at','pid','stdout_log_path')
        db.execute('INSERT INTO processing_runs VALUES (?,?,?,?,?,?,?,?,?,?)', [run.get(k) for k in fields])

    def test_terminal_ack_timeout_is_not_live_work_and_leaves_all_receipts_unchanged(self):
        before = hashlib.sha256(self.database.read_bytes()).hexdigest()
        request = self.fixture.request_path.read_bytes()
        self.assertTrue(launcher.stopped_late_download_receipt(self.run))
        self.assertEqual(launcher.active_work(self.database), [])
        self.assertEqual(hashlib.sha256(self.database.read_bytes()).hexdigest(), before)
        self.assertEqual(self.fixture.request_path.read_bytes(), request)
        self.assertFalse((self.fixture.directory/'one_click_download_repair.json').exists())

    def test_active_live_reused_or_uninspectable_pid_never_qualifies(self):
        for changed in ({'status':'running'}, {'status':'queued'}, {'status':'UNKNOWN_EXTERNAL_REQUEST'},
                        {'finished_at':None}, {'pid':None}, {'pid':0}, {'pid':True},
                        {'exit_code':None}, {'exit_code':False}, {'provider':'PaidVisionProvider'}):
            with self.subTest(changed=changed):
                self.assertFalse(launcher.stopped_late_download_receipt({**self.run, **changed}))
        with patch.object(launcher, 'process_exited', return_value=False):
            self.assertFalse(launcher.stopped_late_download_receipt(self.run))
            self.assertTrue(launcher.active_work(self.database))

    def test_context_run_task_bg_or_saved_result_changes_keep_stop_blocked(self):
        original = json.loads(self.context_path.read_text())
        changes = ({'run_id':'foreign-run'}, {'task_id':'foreign-task'},
                   {'job':{**original['job'], 'id':'BG01'}},
                   {'job':{**original['job'], 'prompt':'different prompt'}})
        for changed in changes:
            with self.subTest(changed=changed):
                self.context_path.write_text(json.dumps({**original, **changed}))
                self.assertFalse(launcher.stopped_late_download_receipt(self.run))
        self.context_path.write_text(json.dumps(original))
        for changed in ({'task_id':'foreign-task'}, {'context_id':'foreign-context'},
                        {'stage':'prompt'}, {'error_message':'not an image timeout'},
                        {'error_code':'UNKNOWN_EXTERNAL_RESULT'}, {'status':'READY'}):
            with self.subTest(changed=changed):
                self.result_path.write_text(json.dumps({**self.result, **changed}))
                self.assertFalse(launcher.stopped_late_download_receipt(self.run))

    def test_ack_or_original_claim_tamper_remains_unknown(self):
        ack = self.fixture.directory/'rpa_submit_receipt.json'
        original = ack.read_bytes()
        value = json.loads(original)
        ack.write_text(json.dumps({**value, 'status':'unknown'}))
        self.assertFalse(launcher.stopped_late_download_receipt(self.run))
        ack.write_bytes(original)
        claim = self.fixture.recovery_claim
        value = json.loads(claim.read_text())
        claim.write_text(json.dumps({**value, 'execution_id':'f'*32}))
        self.assertFalse(launcher.stopped_late_download_receipt(self.run))

    def test_explicit_download_permit_marker_or_current_claim_prevents_shutdown(self):
        for name in ('one_click_download_repair.json', 'late_bound_download_intent.json'):
            path = self.fixture.directory/name
            path.write_text('{}')
            self.assertFalse(launcher.stopped_late_download_receipt(self.run), name)
            path.unlink()
        path = self.fixture.queue/(self.fixture.request['execution_id']+'.download-recovery-0123456789ab.claim.json')
        path.write_text('{}')
        self.assertFalse(launcher.stopped_late_download_receipt(self.run))

    def test_duplicate_original_request_or_symlink_receipt_does_not_qualify(self):
        duplicate = self.fixture.directory.parent.parent/('9'*64)/self.fixture.directory.name/'background_image_request.json'
        duplicate.parent.mkdir(parents=True)
        duplicate.write_bytes(self.fixture.request_path.read_bytes())
        self.assertFalse(launcher.stopped_late_download_receipt(self.run))
        duplicate.unlink()
        moved = self.result_path.with_suffix('.saved')
        self.result_path.rename(moved)
        self.result_path.symlink_to(moved)
        self.assertFalse(launcher.stopped_late_download_receipt(self.run))

    def test_other_unknown_or_active_execution_still_blocks(self):
        self.assertEqual(launcher.active_work(self.database), [])
        other = {**self.run, 'id':'other-unknown', 'task_id':'other-task', 'provider':'PaidVisionProvider'}
        with sqlite3.connect(self.database) as db:
            self.insert(db, other)
        self.assertTrue(launcher.active_work(self.database))
        with sqlite3.connect(self.database) as db:
            db.execute('DELETE FROM processing_runs WHERE id=?', ('other-unknown',))
            self.insert(db, {**other, 'status':'running', 'error_code':None})
        self.assertTrue(launcher.active_work(self.database))


if __name__ == '__main__':
    unittest.main()
