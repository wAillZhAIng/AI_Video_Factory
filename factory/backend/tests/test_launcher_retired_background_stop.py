import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from app.integrations import retired_background_receipts as receipts
from test_factory_launcher import launcher


class LauncherRetiredBackgroundStopTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        root_patch = patch.object(launcher, 'ROOT', self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)
        module = self.root / 'backend/app/integrations/retired_background_receipts.py'
        module.parent.mkdir(parents=True)
        shutil.copyfile(receipts.__file__, module)
        self.database = self.root / 'backend/factory.db'
        self.storage = self.root / 'storage'
        queue = self.storage / 'rpa/rpa_queue'
        queue.mkdir(parents=True)
        saved = []
        for digit, status in (('1', 'failed'), ('2', 'READY')):
            execution, identity = digit * 32, digit * 64
            request = queue.parent / execution / 'background_image_request.json'
            request.parent.mkdir()
            record = {'request_path': str(request), 'execution_id': execution, 'identity': identity}
            for path in (request, queue / f'{execution}.json', queue / f'{execution}.claim.json'):
                path.write_text(json.dumps(record))
            self.response = request.with_name('rpa_response.json')
            self.response.write_text(json.dumps({**record, 'status': status}))
            saved.append(receipts._receipt(self.storage, execution, str(request), identity))
        marker = {'status': 'INVALIDATED', 'audit_id': 'deletion-audit'}
        context = {'production': {'asset_family_deleted': marker}}
        archive = {'groups': [{'task_id': 'task-1', 'original_run_id': 'old-run', 'tickets': saved}]}
        with sqlite3.connect(self.database) as db:
            db.execute('CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT, context TEXT)')
            db.execute('INSERT INTO tasks VALUES (?, ?, ?)', ('task-1', 'CANCELLED', json.dumps(context)))
            db.execute('CREATE TABLE audit_logs (id TEXT PRIMARY KEY, action TEXT, task_id TEXT, entity_id TEXT, message TEXT)')
            db.execute("INSERT INTO audit_logs VALUES ('deletion-audit', 'asset.family_delete', 'task-1', 'asset', '{}')")
            db.execute('INSERT INTO audit_logs VALUES (?, ?, ?, ?, ?)',
                ('retirement-audit', receipts.RETIREMENT_ACTION, 'task-1', 'deletion-audit', json.dumps(archive)))
            db.execute('CREATE TABLE processing_runs (id TEXT PRIMARY KEY, task_id TEXT, provider TEXT, stage TEXT, status TEXT, error_code TEXT, pid INTEGER, exit_code INTEGER, finished_at TEXT)')
            db.execute("INSERT INTO processing_runs VALUES ('old-run', 'task-1', 'BackgroundRPAAdapter', 'background', 'waiting_review', 'UNKNOWN_EXTERNAL_REQUEST', 123, 2, '2026-11-04T00:00:00Z')")

    def test_verified_archive_with_exited_worker_removes_only_historical_blocker(self):
        before = hashlib.sha256(self.database.read_bytes()).hexdigest()
        with patch.object(launcher.os, 'kill', side_effect=ProcessLookupError()) as inspect:
            self.assertEqual(launcher.active_work(self.database), [])
            inspect.assert_called_once_with(123, 0)
        self.assertEqual(hashlib.sha256(self.database.read_bytes()).hexdigest(), before)

    def test_changed_receipt_or_missing_deletion_audit_still_blocks(self):
        original = self.response.read_bytes()
        self.response.write_text('{}')
        with patch.object(launcher, 'process_exited', return_value=False), patch.object(launcher, 'finished_worker_exited', return_value=True) as inspect:
            self.assertTrue(launcher.active_work(self.database))
            inspect.assert_not_called()
        self.response.write_bytes(original)
        with sqlite3.connect(self.database) as db:
            db.execute("DELETE FROM audit_logs WHERE id = 'deletion-audit'")
        with patch.object(launcher, 'process_exited', return_value=False), patch.object(launcher, 'finished_worker_exited', return_value=True) as inspect:
            self.assertTrue(launcher.active_work(self.database))
            inspect.assert_not_called()

    def test_worker_and_independent_active_runs_remain_stop_blockers(self):
        with patch.object(launcher, 'process_exited', return_value=False), patch.object(launcher, 'finished_worker_exited', return_value=False) as inspect:
            self.assertTrue(launcher.active_work(self.database))
            inspect.assert_called_once()
        with sqlite3.connect(self.database) as db:
            db.execute('CREATE TABLE publish_runs (status TEXT)')
            db.execute("INSERT INTO publish_runs VALUES ('SUBMITTED')")
            db.execute("INSERT INTO processing_runs VALUES ('new-run', 'task-1', 'BackgroundRPAAdapter', 'background', 'running', NULL, 567, NULL, NULL)")
        with patch.object(launcher, 'finished_worker_exited', return_value=True):
            blockers = launcher.active_work(self.database, storage_root=self.storage)
        self.assertEqual(len(blockers), 2, blockers)
        self.assertTrue(any(row.startswith('processing_runs: 1') for row in blockers))
        self.assertTrue(any(row.startswith('publish_runs: 1') for row in blockers))
