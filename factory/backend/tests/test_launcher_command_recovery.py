"""Kernel command-lock recovery in isolated temporary projects only.

Real child processes never call the launcher's main, touch a service port, or
open a production database. A terminated holder proves crash recovery without
removing/replacing the lock inode.
"""
import importlib.util
import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


LAUNCHER_PATH = Path(__file__).resolve().parents[2] / 'scripts/factory_launcher.py'


def load_launcher(path):
    spec = importlib.util.spec_from_file_location('isolated_command_lock_launcher', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


launcher = load_launcher(LAUNCHER_PATH)

HOLDER_CODE = r'''
import importlib.util, sys
from pathlib import Path
try:
    spec = importlib.util.spec_from_file_location('isolated_holder_launcher', sys.argv[1])
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    fd = module.acquire_command_lock(Path(sys.argv[2]), Path(sys.argv[3]))
    print('HELD', flush=True)
    sys.stdin.read(1)
    module.release_command_lock(fd)
except Exception as exc:
    print('ERROR:' + type(exc).__name__ + ':' + str(exc), flush=True)
    raise
'''


@unittest.skipIf(os.name == 'nt', 'Real POSIX process-identity checks for the Mac launcher')
class CommandLockRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='factory-command-lock-unit-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.lock = self.root / 'command-8000-3000.lock'

    @staticmethod
    def stop_child(child):
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)
        for stream in (child.stdin, child.stdout, child.stderr):
            if stream:
                stream.close()

    def child(self, args):
        child = subprocess.Popen(args, cwd=self.root, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.stop_child, child)
        return child

    def ready(self, child, expected='HELD'):
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ)
            self.assertTrue(selector.select(5), 'Isolated child did not report readiness')
        line = child.stdout.readline().strip()
        self.assertEqual(line, expected, 'Isolated child response: ' + line)

    def holder(self):
        child = self.child([sys.executable, '-B', '-u', '-c', HOLDER_CODE,
            str(LAUNCHER_PATH), str(self.lock), str(self.root)])
        self.ready(child)
        return child

    def acquire(self):
        fd = launcher.acquire_command_lock(self.lock, self.root)
        self.assertIsInstance(fd, int)
        self.assertGreaterEqual(fd, 0)
        return fd

    def test_real_child_holder_excludes_parent_and_available_probe(self):
        holder = self.holder()
        before, inode = self.lock.read_bytes(), self.lock.stat().st_ino
        with self.assertRaises((OSError, RuntimeError)):
            launcher.acquire_command_lock(self.lock, self.root)
        self.assertFalse(launcher.command_lock_available(self.lock, self.root))
        self.assertIsNone(holder.poll())
        self.assertEqual(self.lock.read_bytes(), before)
        self.assertEqual(self.lock.stat().st_ino, inode)

    def test_kernel_releases_crashed_holder_without_unlinking_or_changing_inode(self):
        holder = self.holder()
        inode = self.lock.stat().st_ino
        old = json.loads(self.lock.read_text())
        self.assertEqual(old['schema'], 'factory.command-lock.v2')
        self.assertEqual(old['pid'], holder.pid)
        holder.kill()
        holder.wait(timeout=5)
        self.assertTrue(self.lock.exists())
        self.assertEqual(self.lock.stat().st_ino, inode)
        fd = self.acquire()
        try:
            saved = json.loads(self.lock.read_text())
            self.assertEqual(saved['schema'], 'factory.command-lock.v2')
            self.assertEqual(saved['pid'], os.getpid())
            self.assertEqual(Path(saved['root']), self.root)
            self.assertEqual(self.lock.stat().st_ino, inode)
        finally:
            launcher.release_command_lock(fd)
        self.assertEqual(self.lock.stat().st_ino, inode)

    def test_release_and_reacquire_preserve_inode_and_never_unlink(self):
        inode = None
        for _ in range(3):
            fd = self.acquire()
            try:
                current = self.lock.stat().st_ino
                inode = current if inode is None else inode
                self.assertEqual(current, inode)
                with patch.object(Path, 'unlink', side_effect=AssertionError('lock inode must persist')):
                    launcher.release_command_lock(fd)
                fd = None
                self.assertTrue(self.lock.exists())
                self.assertEqual(self.lock.stat().st_ino, inode)
            finally:
                if fd is not None:
                    launcher.release_command_lock(fd)
        self.assertTrue(launcher.command_lock_available(self.lock, self.root))
        self.assertEqual(self.lock.stat().st_ino, inode)

    def test_exited_legacy_pid_is_migrated_after_real_process_exit(self):
        dead = self.child([sys.executable, '-B', '-c', 'pass'])
        dead.wait(timeout=5)
        self.lock.write_text(str(dead.pid))
        inode = self.lock.stat().st_ino
        fd = self.acquire()
        try:
            self.assertEqual(json.loads(self.lock.read_text())['schema'], 'factory.command-lock.v2')
            self.assertEqual(self.lock.stat().st_ino, inode)
        finally:
            launcher.release_command_lock(fd)

    def test_real_live_legacy_project_launcher_is_not_reclaimed(self):
        script = self.root / 'scripts/factory_launcher.py'
        script.parent.mkdir()
        script.write_text("import sys\nprint('LEGACY_READY', flush=True)\nsys.stdin.read(1)\n")
        owner = self.child([sys.executable, '-B', '-u', str(script)])
        self.ready(owner, 'LEGACY_READY')
        self.lock.write_text(str(owner.pid))
        before, inode = self.lock.read_bytes(), self.lock.stat().st_ino
        with self.assertRaises((OSError, RuntimeError)):
            launcher.acquire_command_lock(self.lock, self.root)
        self.assertFalse(launcher.command_lock_available(self.lock, self.root))
        self.assertEqual(self.lock.read_bytes(), before)
        self.assertEqual(self.lock.stat().st_ino, inode)
        self.assertIsNone(owner.poll())

    def test_legacy_owner_inspection_unknown_is_refused_without_overwriting_record(self):
        self.lock.write_text(str(os.getpid()))
        before, inode = self.lock.read_bytes(), self.lock.stat().st_ino
        with patch.object(launcher, 'process_exited', return_value=False), \
                patch.object(launcher, 'process_info', return_value=None):
            with self.assertRaises((OSError, RuntimeError)):
                launcher.acquire_command_lock(self.lock, self.root)
            self.assertFalse(launcher.command_lock_available(self.lock, self.root))
        self.assertEqual(self.lock.read_bytes(), before)
        self.assertEqual(self.lock.stat().st_ino, inode)

    def test_explicit_nonlauncher_pid_reuse_can_migrate_old_legacy_record(self):
        self.lock.write_text('0')
        old = time.time() - 120
        os.utime(self.lock, (old, old))
        owner = self.child([sys.executable, '-B', '-u', '-c',
            "import sys; print('UNRELATED_READY', flush=True); sys.stdin.read(1)"])
        self.ready(owner, 'UNRELATED_READY')
        # Preserve the old file's timestamp to model a recycled PID. Its current
        # command is independently inspected and is not a project launcher.
        self.lock.write_text(str(owner.pid))
        os.utime(self.lock, (old, old))
        inode = self.lock.stat().st_ino
        fd = self.acquire()
        try:
            self.assertEqual(self.lock.stat().st_ino, inode)
            self.assertIsNone(owner.poll())
        finally:
            launcher.release_command_lock(fd)

    def test_unlocked_v2_old_pid_receipt_does_not_outlive_kernel_ownership(self):
        self.lock.write_text(json.dumps({'schema':'factory.command-lock.v2',
            'pid':os.getpid(), 'root':str(self.root), 'acquired_at':1}))
        inode = self.lock.stat().st_ino
        fd = self.acquire()
        try:
            self.assertEqual(self.lock.stat().st_ino, inode)
        finally:
            launcher.release_command_lock(fd)

    def test_corrupt_legacy_record_stays_untouched_and_does_not_leak_kernel_lock(self):
        self.lock.write_text('not-an-owner')
        before = self.lock.read_bytes()
        self.assertFalse(launcher.command_lock_available(self.lock, self.root))
        self.assertEqual(self.lock.read_bytes(), before)
        # Replacing only this isolated fixture's invalid data proves that the
        # failed admission closed its descriptor and released its kernel lock.
        self.lock.write_text('')
        fd = self.acquire()
        launcher.release_command_lock(fd)


class PendingServiceIdentityTests(unittest.TestCase):
    def setUp(self):
        self.root = Path('/isolated/factory')
        self.saved = {'pid':12345, 'start':'2026-11-03T22:00:00',
            'command':'next-server', 'cwd':str(self.root/'frontend'), 'parent':1}
        self.owned = {'parent':dict(self.saved), 'listener':dict(self.saved)}

    def test_exact_unbound_frontend_process_is_returned_for_waiting_without_spawning(self):
        with patch.object(launcher, 'process_info', return_value=dict(self.saved)), \
                patch.object(launcher.subprocess, 'Popen', side_effect=AssertionError('must not spawn')):
            self.assertEqual(launcher.verified_pending_process(self.owned, self.root, 'frontend'), self.saved)

    def test_reused_pid_with_different_start_and_role_is_not_an_owned_pending_service(self):
        unrelated = {**self.saved, 'start':'2026-11-03T23:00:00', 'command':'unrelated', 'cwd':'/unrelated'}
        with patch.object(launcher, 'process_info', return_value=unrelated):
            self.assertIsNone(launcher.verified_pending_process(self.owned, self.root, 'frontend'))

    def test_matching_start_but_wrong_role_or_project_is_not_adopted(self):
        for changed in ({'command':'not-a-service'}, {'cwd':'/another/frontend'}):
            with self.subTest(changed=changed), patch.object(launcher, 'process_info', return_value={**self.saved, **changed}):
                self.assertIsNone(launcher.verified_pending_process(self.owned, self.root, 'frontend'))

    def test_live_pid_with_uninspectable_identity_blocks_duplicate_start(self):
        with patch.object(launcher, 'process_info', return_value=None), \
                patch.object(launcher, 'process_exited', return_value=False):
            with self.assertRaises(RuntimeError):
                launcher.verified_pending_process(self.owned, self.root, 'frontend')


if __name__ == '__main__':
    unittest.main()
