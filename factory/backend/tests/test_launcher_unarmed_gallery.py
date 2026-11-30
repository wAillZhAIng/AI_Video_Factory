"""UNIT_ONLY: a consumed history plus one unarmed original gallery hold."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import types
import unittest
from unittest.mock import Mock, patch

import test_launcher_late_download as base

path = Path(os.environ.get('FACTORY_STAGED_LAUNCHER', str(Path(__file__).resolve().parents[2] / 'scripts/factory_launcher.py')))
spec = importlib.util.spec_from_file_location('unarmed_gallery_launcher', path)
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)


class UnarmedGalleryMaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.fixture = base.LauncherLateDownloadTests('runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        f = self.fixture
        self.root, self.storage, self.db, self.run = f.root, f.storage, f.database, f.run
        self.directory, self.request = f.fixture.directory, f.fixture.request
        self.diagnostic = self.directory / 'rpa_dom_diagnostic_1793845656456219000.json'
        self.diagnostic.write_text(json.dumps({'identity': self.request['identity'],
            'execution_id': self.request['execution_id'], 'handler_fingerprint': base.late_fixtures.desktop.HANDLER_FINGERPRINT,
            'prompt_matches': True, 'prompt_turn_key': 'original-user-turn',
            'bound_turn_key': 'original-user-turn', 'bound_image_count': 0}))
        self.receipt = {'id': 'already-consumed-original', 'task_id': self.run['task_id']}
        self.runtime = types.SimpleNamespace(_reconciled_existing_ticket_requests=lambda storage: {},
            unresolved_business_tickets=Mock(return_value=None))
        for patcher in (patch.object(launcher, 'ROOT', self.root),
                        patch.object(launcher, 'process_exited', return_value=True),
                        patch.object(launcher, '_consumed_existing_image_maintenance', side_effect=AssertionError('No recursive history exemption')),
                        patch.object(launcher, '_consumed_explicit_retry_maintenance', side_effect=AssertionError('No recursive history exemption'))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def allowed(self):
        return launcher._other_finished_lookup_allows_web_maintenance(self.receipt, self.storage, self.db, self.runtime)

    def test_exact_unarmed_terminal_gallery_sibling_allows_web_maintenance_without_mutation(self):
        before = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in self.storage.rglob('*') if p.is_file()}
        db_sha = hashlib.sha256(self.db.read_bytes()).hexdigest()
        self.assertTrue(self.allowed())
        self.assertEqual(before, {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in self.storage.rglob('*') if p.is_file()})
        self.assertEqual(db_sha, hashlib.sha256(self.db.read_bytes()).hexdigest())
        self.runtime.unresolved_business_tickets.assert_called_once()
        self.assertFalse(self.runtime.unresolved_business_tickets.call_args.kwargs['require_recovery_permit'])

    def test_extra_claim_intent_or_existing_image_blocks(self):
        paths = [self.directory / 'one_click_download_repair.json', self.directory / 'late_bound_download_intent.json',
                 self.directory / 'background.png', self.directory / 'rpa_generated_image.json',
                 self.fixture.fixture.queue / (self.request['execution_id'] + '.download-recovery-000000000000.claim.json')]
        for p in paths:
            with self.subTest(path=p.name):
                p.write_text('{}')
                self.assertFalse(self.allowed())
                p.unlink()

    def test_unreviewed_or_wrong_empty_gallery_diagnostic_blocks(self):
        raw = self.diagnostic.read_bytes()
        for key, value in [('handler_fingerprint', 'unreviewed'), ('identity', 'f' * 64),
                           ('prompt_matches', False), ('bound_turn_key', 'history-turn'),
                           ('bound_image_count', 1), ('bound_image_count', False)]:
            with self.subTest(key=key, value=value):
                z = json.loads(raw)
                z[key] = value
                self.diagnostic.write_text(json.dumps(z))
                self.assertFalse(self.allowed())
                self.diagnostic.write_bytes(raw)
        self.diagnostic.unlink()
        self.assertFalse(self.allowed())

    def test_missing_ack_active_worker_second_unknown_and_queue_hold_block(self):
        ack = self.directory / 'rpa_submit_receipt.json'
        raw = ack.read_bytes()
        ack.unlink()
        self.assertFalse(self.allowed())
        ack.write_bytes(raw)
        with patch.object(launcher, 'process_exited', return_value=False):
            self.assertFalse(self.allowed())
        self.runtime.unresolved_business_tickets.return_value = 'RPA_BUSINESS_REQUEST_UNCONFIRMED'
        self.assertFalse(self.allowed())
        self.runtime.unresolved_business_tickets.return_value = None
        with sqlite3.connect(self.db) as db:
            self.fixture.insert(db, {**self.run, 'id': 'second-unknown'})
        self.assertFalse(self.allowed())


if __name__ == '__main__':
    unittest.main()
