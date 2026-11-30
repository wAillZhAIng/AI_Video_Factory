import json
import logging
import os
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app import runtime_paths
from app.config import Settings
from app.integrations.legacy import browser_client
from app.integrations.legacy.collector_adapter import LegacyCollectorAdapter
from app.integrations.legacy.video_adapter import LegacyVideoAdapter, VideoFusionComposeAdapter


class NativeIntegrationPathTests(unittest.TestCase):
    def test_windows_settings_defaults_use_scripts_python_and_current_quality_runtime(self):
        with patch.object(runtime_paths.sys, 'platform', 'win32'):
            settings = Settings(_env_file=None, legacy_tiktok_auto_root=Path('/fixture/TikTok_Auto'),
                                legacy_video_auto_root=Path('/fixture/video_auto'))
        self.assertEqual(settings.legacy_tiktok_auto_python, Path('/fixture/TikTok_Auto/.venv/Scripts/python.exe'))
        self.assertEqual(settings.legacy_video_auto_python, Path('/fixture/video_auto/.venv/Scripts/python.exe'))
        self.assertEqual(settings.quality_python, Path(sys.executable))

    def test_explicit_interpreters_are_never_replaced(self):
        with patch.object(runtime_paths.sys, 'platform', 'win32'):
            settings = Settings(_env_file=None, legacy_tiktok_auto_python=Path('/existing/tiktok/python.exe'),
                legacy_video_auto_python=Path('/existing/video/python.exe'), quality_python=Path('/existing/quality/python.exe'))
        self.assertEqual(settings.legacy_tiktok_auto_python, Path('/existing/tiktok/python.exe'))
        self.assertEqual(settings.legacy_video_auto_python, Path('/existing/video/python.exe'))
        self.assertEqual(settings.quality_python, Path('/existing/quality/python.exe'))

    def test_posix_venv_default_retains_native_layout(self):
        with patch.object(runtime_paths.sys, 'platform', 'darwin'):
            self.assertEqual(runtime_paths.venv_python(Path('/existing')), Path('/existing/.venv/bin/python'))

    def test_adapters_use_native_paths(self):
        root = Path('/fixture/video_auto')
        with patch.object(runtime_paths.sys, 'platform', 'win32'):
            for adapter in (LegacyCollectorAdapter(root, root), LegacyVideoAdapter(root),
                            VideoFusionComposeAdapter(root)):
                self.assertEqual(adapter.python_path, root / '.venv/Scripts/python.exe')

    def test_chrome_windows_candidates_use_existing_installation(self):
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / 'Google/Chrome/Application/chrome.exe'
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b'unit fixture, not an executable')
            with patch.object(runtime_paths.sys, 'platform', 'win32'), patch.dict(runtime_paths.os.environ, {'ProgramFiles': directory}):
                self.assertEqual(runtime_paths.chrome_executable(), executable)

    def test_mac_launcher_wraps_launch_but_inherits_existing_methods(self):
        class Legacy:
            def connect(self):
                return self
            def close(self):
                pass
        with patch.object(browser_client.sys, 'platform', 'darwin'):
            native = browser_client.native_browser_class(Legacy)
        self.assertTrue(issubclass(native, Legacy))
        self.assertIs(native.connect, Legacy.connect)
        self.assertIs(native.close, Legacy.close)
        self.assertTrue(native.detach_chrome)

    def test_other_platforms_retain_original_launch_class(self):
        class Legacy:
            pass
        with patch.object(browser_client.sys, 'platform', 'linux'):
            self.assertIs(browser_client.native_browser_class(Legacy), Legacy)

    def native_client(self, profile, endpoint, platform='win32'):
        class Legacy:
            def __init__(self):
                self.config = {'profile_path': str(profile), 'cdp_endpoint': endpoint}
                self.logger = logging.getLogger('isolated-windows-launch-test')
                self.keep_chrome_running = False
        with patch.object(browser_client.sys, 'platform', platform):
            return browser_client.native_browser_class(Legacy)()

    def test_windows_launch_reuses_profile_and_configured_loopback_port(self):
        with tempfile.TemporaryDirectory() as directory:
            client = self.native_client(Path(directory), 'http://127.0.0.1:9433')
            with patch.object(browser_client, 'chrome_executable', return_value=Path(sys.executable)), \
                 patch.object(browser_client.subprocess, 'Popen', return_value=Mock()) as launch, \
                 patch.object(browser_client.socket, 'create_connection') as connection:
                client._start_debug_chrome()
            arguments = launch.call_args.args[0]
            self.assertIn('--remote-debugging-port=9433', arguments)
            self.assertIn('--remote-debugging-address=127.0.0.1', arguments)
            self.assertIn(f'--user-data-dir={Path(directory).resolve()}', arguments)
            self.assertFalse(launch.call_args.kwargs['shell'])
            self.assertNotIn('start_new_session', launch.call_args.kwargs)
            self.assertFalse(client.keep_chrome_running)
            connection.assert_called_once_with(('127.0.0.1', 9433), timeout=.5)

    def test_windows_launch_cannot_create_a_new_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / 'not-created'
            client = self.native_client(missing, 'http://127.0.0.1:9433')
            with patch.object(browser_client.subprocess, 'Popen') as launch:
                with self.assertRaisesRegex(RuntimeError, 'EXISTING_CHROME_PROFILE_REQUIRED'):
                    client._start_debug_chrome()
                launch.assert_not_called()
            self.assertFalse(missing.exists())

    def test_windows_launch_rejects_remote_or_credential_endpoint(self):
        with tempfile.TemporaryDirectory() as directory:
            for endpoint in ('http://example.com:9433', 'http://user:secret@127.0.0.1:9433', 'http://127.0.0.1:9433?token=secret'):
                client = self.native_client(Path(directory), endpoint)
                with patch.object(browser_client.subprocess, 'Popen') as launch:
                    with self.assertRaisesRegex(ValueError, 'EXISTING_LOCAL_CDP_REQUIRED'):
                        client._start_debug_chrome()
                    launch.assert_not_called()

    def test_mac_launch_detaches_only_new_browser_and_retains_original_config(self):
        with tempfile.TemporaryDirectory() as directory:
            client = self.native_client(Path(directory), 'http://127.0.0.1:9433', 'darwin')
            config = client.config.copy()
            with patch.object(browser_client, 'chrome_executable', return_value=Path(sys.executable)), \
                    patch.object(browser_client.subprocess, 'Popen', return_value=Mock()) as launch, \
                    patch.object(browser_client.socket, 'create_connection'):
                client._start_debug_chrome()
            self.assertTrue(launch.call_args.kwargs['start_new_session'])
            self.assertTrue(client.keep_chrome_running)
            self.assertEqual(client.config, config)
            self.assertIn(f'--user-data-dir={Path(directory).resolve()}', launch.call_args.args[0])

    def test_mac_launch_rejects_missing_profile_executable_and_nonlocal_endpoints(self):
        with tempfile.TemporaryDirectory() as directory:
            for endpoint in ('https://127.0.0.1:9433', 'http://remote.invalid:9433', 'http://user:secret@127.0.0.1:9433',
                             'http://127.0.0.1:9433?token=secret', 'http://127.0.0.1:9433#token'):
                client = self.native_client(Path(directory), endpoint, 'darwin')
                with patch.object(browser_client.subprocess, 'Popen') as launch:
                    with self.assertRaisesRegex(ValueError, 'EXISTING_LOCAL_CDP_REQUIRED'):
                        client._start_debug_chrome()
                    launch.assert_not_called()
            client = self.native_client(Path(directory)/'missing', 'http://127.0.0.1:9433', 'darwin')
            with patch.object(browser_client.subprocess, 'Popen') as launch:
                with self.assertRaisesRegex(RuntimeError, 'EXISTING_CHROME_PROFILE_REQUIRED'):
                    client._start_debug_chrome()
                launch.assert_not_called()
            self.assertFalse((Path(directory)/'missing').exists())
            client = self.native_client(Path(directory), 'http://127.0.0.1:9433', 'darwin')
            with patch.object(browser_client, 'chrome_executable', return_value=Path(directory)/'missing-executable'), \
                    patch.object(browser_client.subprocess, 'Popen') as launch:
                with self.assertRaisesRegex(RuntimeError, 'CHROME_EXECUTABLE_MISSING'):
                    client._start_debug_chrome()
                launch.assert_not_called()

    def test_failed_mac_start_reports_failure_without_killing_any_process(self):
        with tempfile.TemporaryDirectory() as directory:
            client = self.native_client(Path(directory), 'http://127.0.0.1:9433', 'darwin')
            child = Mock(poll=Mock(return_value=1))
            with patch.object(browser_client, 'chrome_executable', return_value=Path(sys.executable)), \
                    patch.object(browser_client.subprocess, 'Popen', return_value=child), \
                    patch.object(browser_client.socket, 'create_connection', side_effect=ConnectionRefusedError):
                with self.assertRaisesRegex(RuntimeError, 'CHROME_CDP_UNAVAILABLE'):
                    client._start_debug_chrome()
            child.terminate.assert_not_called()
            child.kill.assert_not_called()

    @unittest.skipUnless(os.name == 'posix' and (Path(__file__).parents[3]/'TikTok_Auto/src/browser.py').is_file(),
                         'Actual POSIX lifecycle fixture uses the existing read-only legacy BrowserClient')
    def test_actual_detached_session_survives_creator_group_exit_and_legacy_close(self):
        backend = Path(__file__).parents[1]
        legacy = Path(__file__).parents[3]/'TikTok_Auto'
        worker_code = '''
import contextlib,json,logging,os,subprocess,sys,time
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,sys.argv[3]); sys.path.insert(0,sys.argv[2])
from src.browser import BrowserClient
from app.integrations.legacy import browser_client
root=Path(sys.argv[1]); ready=root/'fixture-ready.json'
real_popen=subprocess.Popen
dummy="import json,os,sys,time; from pathlib import Path; root=Path(sys.argv[1]); (root/'fixture-ready.json').write_text(json.dumps({'pid':os.getpid(),'sid':os.getsid(0),'pgid':os.getpgrp()})); deadline=time.monotonic()+20; exec(\\"while not (root/'fixture-stop').exists() and time.monotonic()<deadline: time.sleep(.05)\\")"
def launch(_command,**options):
    return real_popen([sys.executable,'-c',dummy,str(root)],**options)
with patch.object(browser_client.sys,'platform','darwin'):
    client=browser_client.native_browser_class(BrowserClient)({'profile_path':root,'cdp_endpoint':'http://127.0.0.1:9433'},root,logging.getLogger('fixture'))
with patch.object(browser_client,'chrome_executable',return_value=Path(sys.executable)), patch.object(browser_client.subprocess,'Popen',side_effect=launch), patch.object(browser_client.socket,'create_connection',return_value=contextlib.nullcontext()):
    client._start_debug_chrome()
deadline=time.monotonic()+3
while not ready.exists() and time.monotonic()<deadline: time.sleep(.01)
data=json.loads(ready.read_text()); client.close()
data.update(worker_pid=os.getpid(),worker_group=os.getpgrp(),keep_running=client.keep_chrome_running,running_after_close=client._chrome_process.poll() is None)
print(json.dumps(data),flush=True)
time.sleep(10)
'''
        with tempfile.TemporaryDirectory() as directory:
            worker = subprocess.Popen([sys.executable, '-c', worker_code, directory, str(legacy), str(backend)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
            browser_pid = None
            try:
                readable, _, _ = select.select([worker.stdout], [], [], 5)
                self.assertTrue(readable, 'Lifecycle fixture failed to report readiness')
                line = worker.stdout.readline()
                self.assertTrue(line, worker.stderr.read() if worker.poll() is not None else 'Missing lifecycle evidence')
                evidence = json.loads(line)
                browser_pid = evidence['pid']
                self.assertEqual(evidence['worker_group'], worker.pid)
                self.assertEqual((evidence['sid'], evidence['pgid']), (browser_pid, browser_pid))
                self.assertNotEqual(evidence['pgid'], evidence['worker_group'])
                self.assertTrue(evidence['keep_running'])
                self.assertTrue(evidence['running_after_close'])
                print('ISOLATED_SESSION_EVIDENCE '+json.dumps(evidence, sort_keys=True), flush=True)
                os.killpg(worker.pid, signal.SIGTERM)
                worker.wait(timeout=3)
                os.kill(browser_pid, 0)
            finally:
                (Path(directory)/'fixture-stop').touch()
                if worker.poll() is None:
                    worker.terminate()
                    worker.wait(timeout=3)
                worker.stdout.close()
                worker.stderr.close()
                if browser_pid is not None:
                    deadline=time.monotonic()+3
                    while time.monotonic()<deadline:
                        try:
                            os.kill(browser_pid, 0)
                        except ProcessLookupError:
                            break
                        time.sleep(.05)
                    else:
                        os.kill(browser_pid, signal.SIGTERM)


if __name__ == '__main__':
    unittest.main()
