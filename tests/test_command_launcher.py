"""Exercise the Finder launcher with fake tools; never start real services."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


LAUNCHER = Path(__file__).resolve().parents[2] / '启动3100工作台.command'


@unittest.skipUnless(shutil.which('zsh'), 'macOS launcher requires zsh')
class CommandLauncherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='工作台 launcher ')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.command = self.root / LAUNCHER.name
        self.command.write_bytes(LAUNCHER.read_bytes())
        self.studio = self.root / 'VideoAutomationStudio'
        self.studio.mkdir()
        (self.studio / 'studio.py').write_text('# synthetic entrypoint\n')
        self.log = self.root / 'calls.log'
        self.tools = self.root / '.local/bin'
        self.tools.mkdir(parents=True)
        self.python = self.studio / 'factory/backend/.venv/bin/python'
        self.python.parent.mkdir(parents=True)
        self.executable(self.python, '''#!/bin/zsh
print -r -- "python:$*" >> "$TEST_LOG"
if [[ "$3" == check ]]; then exit "${CHECK_EXIT:-0}"; fi
if [[ "$3" == verify ]]; then exit "${HEALTH_EXIT:-0}"; fi
/bin/sleep 0.3
exit "${START_EXIT:-0}"
''')
        self.executable(self.tools / 'lsof', '''#!/bin/zsh
[[ "$*" == *":${BUSY_PORT:-none}"* ]]
''')
        self.executable(self.tools / 'curl', '''#!/bin/zsh
print -r -- "curl:$*" >> "$TEST_LOG"
exit 0
''')
        self.executable(self.tools / 'open', '''#!/bin/zsh
print -r -- "open:$*" >> "$TEST_LOG"
''')
        self.executable(self.tools / 'sleep', '#!/bin/zsh\n/bin/sleep 0.01\n')
        self.env = {**os.environ, 'HOME': str(self.root), 'TEST_LOG': str(self.log)}
        for key in ('BUSY_PORT', 'CHECK_EXIT', 'START_EXIT', 'HEALTH_EXIT'):
            self.env.pop(key, None)

    @staticmethod
    def executable(path, content):
        path.write_text(content)
        path.chmod(0o755)

    def launch(self, *args, **env):
        result = subprocess.run(['zsh', str(self.command), *args], cwd='/',
                                env={**self.env, **env}, input='', text=True,
                                capture_output=True, timeout=10)
        calls = self.log.read_text() if self.log.exists() else ''
        return result, calls

    def test_start_uses_checkout_python_and_opens_only_after_readiness(self):
        result, calls = self.launch()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f'python:-B {self.studio}/studio.py check', calls)
        self.assertIn(f'python:-B {self.studio}/studio.py start', calls)
        self.assertNotIn('--live', calls)
        self.assertIn(f'python:-B {self.studio}/studio.py verify', calls)
        self.assertIn('真实执行模式', result.stdout)
        self.assertIn('http://127.0.0.1:3100/cutout', calls)
        self.assertIn('open:http://127.0.0.1:3100/cutout', calls)
        self.assertLess(calls.index('curl:'), calls.index('open:'))

    def test_non_real_backend_never_opens_browser(self):
        result, calls = self.launch(HEALTH_EXIT='2')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f'python:-B {self.studio}/studio.py verify', calls)
        self.assertNotIn('open:', calls)

    def test_occupied_ports_never_start_or_kill_services(self):
        for port in ('3100', '8100', '8865'):
            with self.subTest(port=port):
                result, calls = self.launch(BUSY_PORT=port)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(port, result.stdout + result.stderr)
                self.assertNotIn('studio.py start', calls)
                self.assertNotIn('open:', calls)

    def test_missing_python_has_actionable_error_without_installing(self):
        self.python.unlink()
        result, calls = self.launch()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Python', result.stdout + result.stderr)
        self.assertEqual(calls, '')

    def test_failed_dependency_check_does_not_launch(self):
        result, calls = self.launch(CHECK_EXIT='2')
        self.assertEqual(result.returncode, 2)
        self.assertNotIn('studio.py start', calls)
        self.assertNotIn('open:', calls)

    def test_start_failure_is_reported_and_status_preserved(self):
        result, calls = self.launch(START_EXIT='7')
        self.assertEqual(result.returncode, 7)
        self.assertIn('7', result.stdout + result.stderr)
        self.assertIn('studio.py start', calls)

    def test_live_or_other_arguments_are_not_forwarded(self):
        result, calls = self.launch('--live')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('studio.py start', calls)
        self.assertNotIn('open:', calls)
