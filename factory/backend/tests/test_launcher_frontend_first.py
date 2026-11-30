"""The management window opens even while backend startup is still pending."""
import importlib.util
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location("frontend_first_launcher", Path(__file__).resolve().parents[2] / "scripts/factory_launcher.py")
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)


class FrontendFirstTests(unittest.TestCase):
    def test_ready_ui_is_opened_before_slow_backend_reports_not_ready(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            next_bin = root / "frontend/node_modules/next/dist/bin/next"
            next_bin.parent.mkdir(parents=True)
            next_bin.touch()
            config = {"backend_port": 8000, "frontend_port": 3000, "timeout_seconds": 90,
                      "frontend_mode": "dev", "open_browser": True, "environment": "production",
                      "execution_mode": "production", "start_comfyui": False}
            front = {"pid": 123, "start": "2030-01-01T00:00:00", "parent": 1,
                     "command": "next-server", "cwd": str(root / "frontend")}
            back = {"pid": 456, "start": "2030-01-01T00:00:01", "parent": 1,
                    "command": "python -m uvicorn app.main:app", "cwd": str(root / "backend")}
            events = []
            def wait(url, role, *args):
                events.append("wait:" + role)
                if role == "backend":
                    raise RuntimeError("backend still initializing")
            def opened(*args, **kwargs):
                events.append("open:frontend")
                return True
            with patch.object(launcher.sys, "argv", ["launcher", "start", "--root", str(root)]), \
                 patch.object(launcher, "load_config", return_value=config), \
                 patch.object(launcher, "runtime_paths", return_value=(root / "db", root / "storage")), \
                 patch.object(launcher, "executable", return_value="/test/runtime"), \
                 patch.object(launcher, "command", return_value="version"), \
                 patch.object(launcher.shutil, "which", return_value=None), \
                 patch.object(launcher, "listeners", side_effect=lambda port: [123] if port == 3000 else []), \
                 patch.object(launcher, "process_info", side_effect=lambda pid: front if pid == 123 else back), \
                 patch.object(launcher, "frontend_api_matches", return_value=True), \
                 patch.object(launcher, "wait_ready", side_effect=wait), \
                 patch.object(launcher, "install_web_watchdog") as guard, \
                 patch.object(launcher.subprocess, "Popen", return_value=Mock(pid=456)) as spawn, \
                 patch.object(launcher.webbrowser, "open", side_effect=opened) as browser, \
                 patch.object(launcher.sys, "stdout", io.StringIO()):
                self.assertEqual(launcher.main(), 1)
            self.assertEqual(events, ["wait:frontend", "open:frontend", "wait:backend"])
            browser.assert_called_once_with("http://127.0.0.1:3000/", new=2)
            guard.assert_called_once()
            spawn.assert_called_once()
            self.assertIn("uvicorn", spawn.call_args.args[0])
            self.assertTrue((root / "logs/launcher/command-8000-3000.lock").exists())


class FinishedWorkerIdentityTests(unittest.TestCase):
    def test_terminal_worker_pid_reuse_is_proven_by_new_process_start(self):
        receipt={"pid":123,"finished_at":"2026-10-28T02:10:49+00:00"}
        with patch.object(launcher,"process_exited",return_value=False), patch.object(launcher,"process_info",return_value={"pid":123,"start":"2026-11-03T22:00:00"}):
            self.assertTrue(launcher.finished_worker_exited(receipt))

    def test_live_old_worker_and_uninspectable_identity_still_block(self):
        receipt={"pid":123,"finished_at":"2026-10-28T02:10:49+00:00"}
        for info in (None,{}, {"start":"2026-10-01T00:00:00+00:00"},{"start":"unavailable"}):
            with self.subTest(info=info), patch.object(launcher,"process_exited",return_value=False), patch.object(launcher,"process_info",return_value=info):
                self.assertFalse(launcher.finished_worker_exited(receipt))
        with patch.object(launcher,"process_exited",return_value=False):
            self.assertFalse(launcher.finished_worker_exited({**receipt,"finished_at":"unknown"}))


class StoppingServiceIdentityTests(unittest.TestCase):
    def test_explicit_stopped_service_is_not_adopted_as_initializing(self):
        owned={"stopped_at":"2030-01-01T00:00:00Z","parent":{"pid":123},"listener":{"pid":123}}
        with patch.object(launcher,"process_info",side_effect=AssertionError("draining process is not a startup candidate")):
            self.assertIsNone(launcher.verified_pending_process(owned,Path("/unit"),"backend"))
