import importlib.util
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
import fcntl
import tempfile
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("studio", Path(__file__).resolve().parents[1] / "studio.py")
studio = importlib.util.module_from_spec(spec)
spec.loader.exec_module(studio)


class StudioConfigurationTests(unittest.TestCase):
    def test_normal_start_does_not_require_or_forward_the_removed_rvm_model(self):
        with patch.dict(os.environ, {"VIDEOSTUDIO_MATTING_MODEL": "/old/rvm.onnx",
                                   "VIDEOFUSION_MATTING_BACKEND": "rvm",
                                   "VIDEOFUSION_EXPECTED_ENGINE": "rvm-mobilenetv3-fp32"}):
            env = studio.settings(SimpleNamespace(port=3100, backend_port=8100, cutout_port=8865))
        self.assertNotIn("VIDEOSTUDIO_MATTING_MODEL", env)
        self.assertEqual(env["VIDEOFUSION_MATTING_BACKEND"], "jianying-fine")
        self.assertEqual(env["VIDEOFUSION_EXPECTED_ENGINE"], "jianying-ui-rpa")
        with tempfile.TemporaryDirectory() as temp, patch.object(studio, "ROOT", Path(temp)), \
                patch.object(studio, "VIDEO_FUSION_ROOT", Path(temp)), patch.object(studio.shutil, "which", return_value="/unit/tool"):
            paths, missing = studio.checks()
        self.assertFalse(any("rvm" in str(path).lower() for path in paths.values()))
        self.assertFalse(any("rvm" in entry.lower() for entry in missing))

    def test_default_runtime_is_real_and_keeps_recovery_paused(self):
        env = studio.settings(SimpleNamespace(port=3100, backend_port=8100, cutout_port=8865, live=False))
        self.assertEqual(env["APP_MODE"], "integration")
        self.assertEqual(env["INTEGRATION_DRY_RUN"], "false")
        self.assertEqual(env["PRODUCTION_RECOVERY_ENABLED"], "true")
        for key in ("AUTOMATIC_RECOVERY_ENABLED", "EXTERNAL_RECOVERY_ENABLED"):
            self.assertEqual(env[key], "false")
        for key in ("STORAGE_ROOT", "VIDEOFUSION_COMPLETED_ROOT", "VIDEOSTUDIO_DATA_DIR",
                    "LEGACY_TIKTOK_AUTO_ROOT", "LEGACY_VIDEO_AUTO_ROOT"):
            self.assertTrue(Path(env[key]).is_relative_to(studio.ROOT), key)
        self.assertEqual(Path(env["FACTORY_VIDEOFUSION_ROOT"]), studio.ROOT / "cutout")
        self.assertEqual(Path(env["VIDEOSTUDIO_DATA_DIR"]), studio.RUNTIME / "cutout")
        self.assertEqual(env["NEXT_PUBLIC_STUDIO_VIDEOFUSION_ONLY"], "1")
        self.assertEqual(env["FACTORY_API_ORIGIN"], "http://127.0.0.1:8100")

    def test_old_environment_and_live_alias_cannot_change_execution_or_recovery(self):
        with patch.dict(os.environ, {"APP_MODE": "mock", "INTEGRATION_DRY_RUN": "true",
                                   "AUTOMATIC_RECOVERY_ENABLED": "true",
                                   "PRODUCTION_RECOVERY_ENABLED": "true",
                                   "EXTERNAL_RECOVERY_ENABLED": "true",
                                   "FACTORY_VIDEOFUSION_ROOT": "/legacy/cutout"}):
            for live in (False, True):
                with self.subTest(live=live):
                    env = studio.settings(SimpleNamespace(port=3100, backend_port=8100, cutout_port=8865, live=live))
                    self.assertEqual(env["APP_MODE"], "integration")
                    self.assertEqual(env["INTEGRATION_DRY_RUN"], "false")
                    self.assertEqual(env["PRODUCTION_RECOVERY_ENABLED"], "true")
                    self.assertEqual(Path(env["FACTORY_VIDEOFUSION_ROOT"]), studio.ROOT / "cutout")
                    for key in ("AUTOMATIC_RECOVERY_ENABLED", "EXTERNAL_RECOVERY_ENABLED"):
                        self.assertEqual(env[key], "false")

    def test_execution_verifier_requires_real_health_not_just_http_success(self):
        import io
        import json
        good = {"app_mode": "integration", "integration_dry_run": False,
                "production_execution_enabled": True}
        for health, expected in ((good, True), ({**good, "integration_dry_run": True}, False),
                                 ({**good, "app_mode": "mock"}, False),
                                 ({**good, "production_execution_enabled": False}, False),
                                 ({}, False), ({**good, "integration_dry_run": "false"}, False)):
            with self.subTest(health=health), patch.object(studio, "urlopen",
                    return_value=io.BytesIO(json.dumps(health).encode())):
                self.assertEqual(studio.execution_ready("http://127.0.0.1:8100"), expected)

    def test_execution_verifier_rejects_unreachable_or_invalid_health(self):
        import io
        from urllib.error import URLError
        with patch.object(studio, "urlopen", side_effect=URLError("offline")):
            self.assertFalse(studio.execution_ready("http://127.0.0.1:8100"))
        for body in (b"not json", b"[]", b"null"):
            with self.subTest(body=body), patch.object(studio, "urlopen", return_value=io.BytesIO(body)):
                self.assertFalse(studio.execution_ready("http://127.0.0.1:8100"))

    def test_execution_verifier_never_uses_system_or_environment_proxy(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Thread
        class HealthHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"app_mode":"integration","integration_dry_run":false,"production_execution_enabled":true}')

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(('127.0.0.1', 0), HealthHandler) as server:
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                with patch('urllib.request._opener', None), \
                        patch('urllib.request.getproxies', return_value={'http': 'http://127.0.0.1:1'}), \
                        patch('urllib.request.proxy_bypass', return_value=False):
                    self.assertTrue(studio.execution_ready(f'http://127.0.0.1:{server.server_port}'))
            finally:
                server.shutdown()
                worker.join()

    def test_verify_action_only_checks_health_and_never_launches(self):
        with patch.object(studio, "execution_ready", return_value=True) as ready, \
                patch.object(studio.subprocess, "Popen") as spawn, patch.object(studio, "checks") as dependencies:
            self.assertEqual(studio.main(["verify", "--backend-port", "8200"]), 0)
            ready.assert_called_once_with("http://127.0.0.1:8200")
            spawn.assert_not_called()
            dependencies.assert_not_called()
        with patch.object(studio, "execution_ready", return_value=False):
            self.assertEqual(studio.main(["verify"]), 2)

    def test_default_check_requires_production_configuration(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(studio, "ROOT", Path(temp)), \
                patch.object(studio, "checks", return_value=({}, [])):
            self.assertEqual(studio.main(["check"]), 2)

    def test_maintenance_blocks_start_before_any_child_is_launched(self):
        with tempfile.TemporaryDirectory() as temp:
            runtime = Path(temp).resolve()
            with (runtime / 'maintenance.lock').open('a+') as held:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with patch.object(studio, 'RUNTIME', runtime), \
                        patch.object(studio, 'checks', return_value=({'Factory Python': '/unit/python', 'Next.js': '/unit/next'}, [])), \
                        patch.object(studio.subprocess, 'Popen') as spawn:
                    self.assertEqual(studio.main(['start']), 2)
                spawn.assert_not_called()

    def test_runtime_lease_preserves_stable_inode_and_blocks_cleanup(self):
        with tempfile.TemporaryDirectory() as temp:
            runtime = Path(temp).resolve()
            path = runtime / 'maintenance.lock'
            path.write_text('retained receipt')
            inode = path.stat().st_ino
            with patch.object(studio, 'RUNTIME', runtime):
                with studio.runtime_lease():
                    with path.open('r+') as contender:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual((path.stat().st_ino, path.read_text()), (inode, 'retained receipt'))
            with path.open('r+') as contender:
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_runtime_lease_does_not_follow_symlinks(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            outside = base / 'outside'; outside.write_text('keep')
            runtime = base / 'runtime'; runtime.mkdir()
            (runtime / 'maintenance.lock').symlink_to(outside)
            with patch.object(studio, 'RUNTIME', runtime), self.assertRaises(OSError):
                with studio.runtime_lease():
                    self.fail('followed symlink lock')
            self.assertEqual(outside.read_text(), 'keep')

    def test_runtime_lease_rejects_hardlinked_receipts(self):
        with tempfile.TemporaryDirectory() as temp:
            runtime = Path(temp).resolve()
            outside = runtime / 'keep'; outside.write_text('keep')
            os.link(outside, runtime / 'maintenance.lock')
            with patch.object(studio, 'RUNTIME', runtime), self.assertRaises(ValueError):
                studio.runtime_lease()
            self.assertEqual(outside.read_text(), 'keep')

    def test_invalid_ports_fail_before_launch(self):
        for ports in ((3100, 3100, 8865), (99, 8100, 8865), (3100, 8100, 65536)):
            with self.subTest(ports=ports), self.assertRaises(ValueError):
                studio.origins(*ports)
