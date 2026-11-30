"""No live servers: subprocess imports use an isolated temporary runtime."""
import fcntl
import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

BACKEND = Path(__file__).resolve().parents[1] / 'factory/backend'
PYTHON = BACKEND / '.venv/bin/python'


class BackendMaintenanceTests(unittest.TestCase):
    def test_backend_lease_preserves_receipt_and_rejects_unsafe_or_occupied_locks(self):
        spec = importlib.util.spec_from_file_location('unit_maintenance', BACKEND / 'app/maintenance.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as temp:
            runtime = Path(temp).resolve()
            path = runtime / 'maintenance.lock'
            path.write_text('keep receipt')
            inode = path.stat().st_ino
            url = 'sqlite:///' + str(runtime / 'factory.sqlite')
            with module.runtime_lease(url):
                with path.open('r+') as exclusive, self.assertRaises(BlockingIOError):
                    fcntl.flock(exclusive, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual((path.stat().st_ino, path.read_text()), (inode, 'keep receipt'))
            with path.open('r+') as exclusive:
                fcntl.flock(exclusive, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaisesRegex(RuntimeError, '维护'):
                    module.runtime_lease(url)
            outside = runtime / 'keep'
            outside.write_text('outside')
            path.unlink()
            os.link(outside, path)
            with self.assertRaises(ValueError):
                module.runtime_lease(url)
            path.unlink()
            path.symlink_to(outside)
            with self.assertRaises(OSError):
                module.runtime_lease(url)
            self.assertEqual(outside.read_text(), 'outside')

    def test_direct_backend_import_is_blocked_before_database_initialization(self):
        with tempfile.TemporaryDirectory() as temp:
            runtime = Path(temp).resolve()
            database = runtime / 'factory.sqlite'
            with (runtime / 'maintenance.lock').open('a+') as held:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                result = subprocess.run([str(PYTHON), '-I', '-B', '-c',
                    'import sys;sys.path.insert(0,sys.argv[1]);import app.main', str(BACKEND)],
                    env={**os.environ, 'DATABASE_URL': 'sqlite:///' + str(database),
                         'STORAGE_ROOT': str(runtime / 'storage'), 'APP_MODE': 'integration',
                         'INTEGRATION_DRY_RUN': 'true', 'FACTORY_MANAGE_VIDEOFUSION': '0',
                         'AUTOMATIC_RECOVERY_ENABLED': 'false'},
                    capture_output=True, text=True, timeout=60)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('维护', result.stderr)
            self.assertFalse(database.exists(), 'must lock before StateRepository creates/initializes DB')


if __name__ == '__main__':
    unittest.main()
