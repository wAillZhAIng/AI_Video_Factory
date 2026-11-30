"""Offline fixtures only: later solved intent must not revive an old stop hold."""
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

import test_launcher_consumed_adoption_maintenance as fixtures

path = Path(os.environ.get('FACTORY_STAGED_LAUNCHER', str(Path(__file__).resolve().parents[2] / 'scripts/factory_launcher.py')))
spec = importlib.util.spec_from_file_location('later_consumed_launcher', path)
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)


class LaterConsumedDownloadTests(unittest.TestCase):
    def setUp(self):
        f = fixtures.ConsumedAdoptionMaintenanceTests('runTest')
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.fixture = f
        self.later = {**f.run, 'id': 'later-bg15', 'pid': 76543,
                      'error_code': 'BACKGROUND_RESULT_VERIFIED_PENDING_CONTINUATION'}
        self.binding = {'version': 'late-bound-background-v1', 'task_id': f.run['task_id'],
            'run_id': self.later['id'], 'identity': 'e' * 64, 'execution_id': 'f' * 32,
            'prompt_id': 'later-prompt', 'person_asset_id': 'same-person'}
        self.intent = {**{k: v for k, v in self.binding.items() if k not in {'version', 'task_id'}},
            'status': 'CONSUMED', 'consumed_at': '2030-01-01T01:00:00Z', 'image_sha256': '1' * 64,
            'late_download_binding': self.binding}
        f.context['production']['bound_download_recovery'] = copy.deepcopy(self.intent)
        f.save_context()
        with sqlite3.connect(f.db) as db:
            f.fixture.insert(db, self.later)
        for p in (patch.object(launcher, 'ROOT', f.root),
                  patch.object(launcher, 'process_exited', return_value=True),
                  patch.object(launcher, '_late_download_maintenance_runtime', return_value=fixtures.runtime)):
            p.start()
            self.addCleanup(p.stop)

    def allowed(self):
        f = self.fixture
        return launcher._consumed_existing_image_maintenance(f.run, f.storage, Path(f.proof['request_path']), f.proof, database=f.db)

    def test_later_completed_intent_and_fully_reconciled_queue_allow_readonly_web_maintenance(self):
        f = self.fixture
        before = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in f.storage.rglob('*') if p.is_file()}
        db_sha = hashlib.sha256(f.db.read_bytes()).hexdigest()
        f.client.request.side_effect = AssertionError('No SDK call allowed')
        self.assertTrue(self.allowed())
        self.assertEqual(db_sha, hashlib.sha256(f.db.read_bytes()).hexdigest())
        self.assertEqual(before, {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in f.storage.rglob('*') if p.is_file()})

    def test_current_unknown_ticket_or_invalid_original_canonical_still_blocks(self):
        f = self.fixture
        f.queue_guard.return_value = 'RPA_BUSINESS_REQUEST_UNCONFIRMED'
        self.assertFalse(self.allowed())
        f.queue_guard.return_value = None
        f.canonical.return_value = {}
        self.assertFalse(self.allowed())

    def test_pending_missing_and_mismatched_later_intent_block(self):
        f = self.fixture
        for update in [{'status': 'PENDING'}, {'image_sha256': ''}, {'consumed_at': None}, {'consumed_at': True},
                       {'run_id': 'foreign-run'}, {'identity': '0' * 64}, {'late_download_binding': {}}]:
            with self.subTest(update=update):
                f.context['production']['bound_download_recovery'] = {**copy.deepcopy(self.intent), **update}
                f.save_context()
                self.assertFalse(self.allowed())
        for missing in ('prompt_id', 'person_asset_id'):
            intent = copy.deepcopy(self.intent)
            intent.pop(missing)
            intent['late_download_binding'].pop(missing)
            f.context['production']['bound_download_recovery'] = intent
            f.save_context()
            self.assertFalse(self.allowed())

    def test_current_run_unknown_active_foreign_or_live_worker_blocks(self):
        f = self.fixture
        for field, value in [('error_code', 'UNKNOWN_EXTERNAL_REQUEST'), ('status', 'running'),
                             ('task_id', 'foreign-task'), ('finished_at', None), ('provider', 'PaidVisionProvider')]:
            with self.subTest(field=field, value=value):
                with sqlite3.connect(f.db) as db:
                    db.execute('UPDATE processing_runs SET ' + field + '=? WHERE id=?', (value, self.later['id']))
                self.assertFalse(self.allowed())
                with sqlite3.connect(f.db) as db:
                    db.execute('UPDATE processing_runs SET ' + field + '=? WHERE id=?', (self.later.get(field), self.later['id']))
        with patch.object(launcher, 'process_exited', return_value=False):
            self.assertFalse(self.allowed())


if __name__ == '__main__':
    unittest.main()
