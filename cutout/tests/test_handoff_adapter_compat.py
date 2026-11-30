import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from server import main


class ReviewedAdapterCompatibilityTests(unittest.TestCase):
    def test_factory_reviewed_store_without_operator_ledger_remains_readable(self):
        with tempfile.TemporaryDirectory() as directory:
            inbox = Path(directory) / 'reviewed.json'
            inbox.write_text('{}')
            store = SimpleNamespace(inbox_path=inbox, entries=lambda: [])
            with patch.object(main, 'handoff_store', store), \
                    patch.object(main, 'handoff_manifest_mtime', None), \
                    patch.object(main, 'handoff_active_media', set()):
                self.assertEqual(main.sync_handoff_media(force=True), [])
                self.assertEqual(main.handoff_manifest_mtime[1], None)

    def test_native_operator_ledger_still_participates_in_refresh_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            inbox = Path(directory) / 'inbox.json'
            operator = Path(directory) / 'operator.json'
            inbox.write_text('{}')
            operator.write_text('{}')
            store = SimpleNamespace(inbox_path=inbox, operator_path=operator, entries=lambda: [])
            with patch.object(main, 'handoff_store', store), \
                    patch.object(main, 'handoff_manifest_mtime', None), \
                    patch.object(main, 'handoff_active_media', set()):
                self.assertEqual(main.sync_handoff_media(force=True), [])
                self.assertIsNotNone(main.handoff_manifest_mtime[1])


if __name__ == '__main__':
    unittest.main()
