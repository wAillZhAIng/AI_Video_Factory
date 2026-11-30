import contextlib
import copy
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load(name, environment, installed):
    spec = importlib.util.spec_from_file_location(name, Path(os.environ.get(environment, str(ROOT / installed))))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


catalog = load('bg15_catalog', 'FACTORY_STAGED_GALLERY_CATALOG', 'app/integrations/background_repair.py')
worker = load('bg15_worker', 'FACTORY_STAGED_GALLERY_WORKER', 'app/integrations/legacy/video_worker.py')


class GalleryCatalogTests(unittest.TestCase):
    def test_late_original_image_uses_loading_repair_class_without_granting_permission(self):
        for status, allowed in [('READY_TO_REPAIR', True), ('WAITING_MANUAL', False), ('RUNNING', False), ('BLOCKED', False)]:
            plan = {'status': status, 'action': 'RECOVER_BOUND_BACKGROUND', 'can_auto_repair': allowed,
                    'download_proof': {'late_bound_image_recovery': True, 'lookup_only': True}, 'paid_requests': 0}
            before = copy.deepcopy(plan)
            result = catalog.matched_repair(plan)
            self.assertEqual(plan, before)
            for key, value in before.items():
                self.assertEqual(result[key], value)
            if status not in {'RUNNING', 'BLOCKED'}:
                self.assertEqual(result['known_bug_id'], 'BG-RPA-GALLERY-LOAD')
                self.assertIn('不重新生成', result['repair_strategy'])

    def test_plain_unknown_is_not_promoted_to_gallery_recovery(self):
        result = catalog.matched_repair({'action': 'CONFIRM_EXTERNAL', 'status': 'WAITING_MANUAL',
                                       'error_code': 'UNKNOWN_EXTERNAL_REQUEST', 'can_auto_repair': False})
        self.assertEqual(result['known_bug_id'], 'BG-UNKNOWN-REQUEST')
        self.assertFalse(result['can_auto_repair'])

    def test_other_lookup_and_explicit_retry_keep_separate_class(self):
        self.assertEqual(catalog.matched_repair({'action': 'RECOVER_BOUND_BACKGROUND',
                         'download_proof': {'lookup_only': True}})['known_bug_id'], 'BG-RPA-PREVIEW-WINDOW')
        self.assertEqual(catalog.matched_repair({'action': 'RETRY_EXPLICIT_BG10_ONCE'})['known_bug_id'],
                         'BG-RPA-EXPLICIT-RISK-ONCE')


class GalleryWorkerTests(unittest.TestCase):
    def run_error(self, message):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            context = root / 'context.json'
            context.write_text(json.dumps({'task_id': 'isolated-gallery-test'}))
            result = root / 'result.json'
            argv = ['worker', '--legacy-root', td, '--stage', 'background', '--context', str(context),
                    '--result', str(result), '--directory', td]
            with patch.object(sys, 'argv', argv), patch.object(worker, 'load_legacy', return_value={}), \
                    patch.object(worker, 'execute_stage', side_effect=RuntimeError(message)), contextlib.redirect_stdout(io.StringIO()):
                exit_code = worker.main()
            return exit_code, json.loads(result.read_text())

    def test_gallery_loading_remains_unknown_non_retryable_without_fake_asset(self):
        exit_code, result = self.run_error('FACTORY_RPA_GALLERY_LOAD_PENDING: 原ACK已核验，原图尚未加载；未重新生成')
        self.assertEqual(exit_code, 2)
        self.assertEqual(result['status'], 'WAITING_REVIEW')
        self.assertEqual(result['error_code'], 'UNKNOWN_EXTERNAL_REQUEST')
        self.assertFalse(result['retryable'])
        self.assertEqual(result['assets'], [])
        self.assertIn('FACTORY_RPA_GALLERY_LOAD_PENDING', result['error_message'])

    def test_real_identity_ambiguity_retains_separate_error(self):
        _, result = self.run_error('FACTORY_RPA_IMAGE_IDENTITY_UNCONFIRMED: ambiguous fixture')
        self.assertEqual(result['status'], 'WAITING_REVIEW')
        self.assertEqual(result['error_code'], 'BACKGROUND_IMAGE_IDENTITY_UNCONFIRMED')
        self.assertFalse(result['retryable'])


if __name__ == '__main__':
    unittest.main()
