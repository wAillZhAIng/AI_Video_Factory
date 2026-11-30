import importlib.util
import hashlib
import io
import json
import sqlite3
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


script = Path(__file__).resolve().parents[2] / "scripts/factory_launcher.py"
spec = importlib.util.spec_from_file_location("factory_launcher", script)
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)


class LauncherTests(unittest.TestCase):
    def test_dev_frontend_uses_webpack_and_production_start_does_not(self):
        self.assertEqual(
            launcher.frontend_command("node", Path("next"), "dev", 3000),
            ["node", "next", "dev", "--hostname", "127.0.0.1", "--port", "3000", "--webpack"],
        )
        self.assertEqual(
            launcher.frontend_command("node", Path("next"), "start", 3000),
            ["node", "next", "start", "--hostname", "127.0.0.1", "--port", "3000"],
        )

    def test_review_contract_checks_live_methods_and_decision_schema(self):
        prefix = "/api/assets/{asset_id}/person-version-"
        queue = "/api/review-production-queue/tasks/{task_id}"
        schema = {"paths": {prefix + "context": {"get": {}}, prefix + "decision": {"post": {}},
                            queue: {"get": {}, "post": {}}},
                  "components": {"schemas": {"PersonVersionDecisionRequest": {"properties": {"continue_production": {}}}}}}
        old_backend = {**schema, "paths": {path: methods for path, methods in schema["paths"].items() if path != queue}}
        for value, expected in ((schema, True), (old_backend, False),
                                ({"paths": {}}, False), ({"paths": schema["paths"]}, False)):
            with patch.object(launcher.HTTP, "open", return_value=io.StringIO(json.dumps(value))) as request:
                self.assertIs(launcher.backend_review_contract_loaded("http://127.0.0.1:8000/api/health"), expected)
                request.assert_called_once_with("http://127.0.0.1:8000/openapi.json", timeout=8)
        with patch.object(launcher.HTTP, "open", side_effect=OSError):
            self.assertIsNone(launcher.backend_review_contract_loaded("http://127.0.0.1:8000/api/health"))

    def test_actual_external_run_tables_block_stop(self):
        with tempfile.TemporaryDirectory() as folder:
            database = Path(folder) / "isolated.db"
            with sqlite3.connect(database) as db:
                db.execute("CREATE TABLE publish_runs (status TEXT)")
                db.execute("INSERT INTO publish_runs VALUES ('RUNNING')")
                db.execute("CREATE TABLE description_generations (status TEXT)")
                db.execute("INSERT INTO description_generations VALUES ('SUBMITTED')")
                db.execute("CREATE TABLE processing_runs (status TEXT)")
                db.execute("INSERT INTO processing_runs VALUES ('VERIFYING')")
            self.assertEqual(len(launcher.active_work(database)), 3)

    def test_same_project_listener_without_parent_chain_is_not_owned(self):
        with patch.object(launcher, "process_info", return_value=None):
            self.assertFalse(launcher.descendant({"pid": 999, "parent": 888}, 777))
            self.assertTrue(launcher.descendant({"pid": 777, "parent": 1}, 777))

    def test_localized_process_dates_keep_exact_numeric_identity(self):
        for english, chinese, expected in (
            ("Sun Oct 25 18:51:27 2026", "日 10月/25 18:51:27 2026", "2026-10-25T18:51:27"),
            ("Mon Jan  5 03:04:05 2026", "一  1月/5 03:04:05 2026", "2026-01-05T03:04:05"),
        ):
            with self.subTest(english=english):
                self.assertEqual(launcher.canonical_start(english), expected)
                self.assertEqual(launcher.canonical_start(chinese), expected)
                self.assertEqual(launcher.canonical_start(expected), expected)
        self.assertEqual(launcher.canonical_start("unrecognized date"), "unrecognized date")

    def test_localized_date_normalization_never_merges_different_instants(self):
        saved = launcher.canonical_start("日 10月/25 18:51:27 2026")
        for different in (
            "Sun Oct 25 18:51:27 2025", "Sun Nov 25 18:51:27 2026",
            "Mon Oct 26 18:51:27 2026", "Sun Oct 25 19:51:27 2026",
            "Sun Oct 25 18:52:27 2026", "Sun Oct 25 18:51:28 2026",
        ):
            with self.subTest(different=different):
                self.assertNotEqual(launcher.canonical_start(different), saved)

    def test_process_disappearing_before_parent_read_is_treated_as_exited(self):
        with patch.object(launcher,"WINDOWS",False), patch.object(launcher,"command",side_effect=[
            "Sun Oct 25 21:22:18 2026", "next-server", "p42\nn/project/frontend", RuntimeError("ps exit 1")]):
            self.assertIsNone(launcher.process_info(42))

    def test_process_exit_is_proven_only_by_process_lookup_failure(self):
        for outcome, expected in (
            (None, False), (ProcessLookupError(), True),
            (PermissionError(), False), (OSError("inspection unavailable"), False),
        ):
            with self.subTest(outcome=type(outcome).__name__):
                with patch.object(launcher.os, "kill", side_effect=outcome) as inspect:
                    self.assertEqual(launcher.process_exited(123), expected)
                    inspect.assert_called_once_with(123, 0)

    def collector_receipt_database(self, database, **overrides):
        receipt = {"status": "FAILED", "error_code": "UNKNOWN_EXTERNAL_REQUEST",
                   "provider": "LegacyCollectorAdapter", "stage": "collector",
                   "exit_code": 0, "finished_at": "2026-10-25T18:51:27", "pid": 123}
        receipt.update(overrides)
        with sqlite3.connect(database) as db:
            db.execute("CREATE TABLE processing_runs (status TEXT, error_code TEXT, provider TEXT, stage TEXT, exit_code INTEGER, finished_at TEXT, pid INTEGER)")
            db.execute("INSERT INTO processing_runs VALUES (?, ?, ?, ?, ?, ?, ?)", tuple(receipt.values()))
        return receipt

    def test_dead_terminal_collector_hold_allows_stop_without_mutating_receipt(self):
        with tempfile.TemporaryDirectory() as folder:
            database = Path(folder) / "isolated.db"
            self.collector_receipt_database(database)
            before = hashlib.sha256(database.read_bytes()).hexdigest()
            with patch.object(launcher.os, "kill", side_effect=ProcessLookupError()) as inspect:
                self.assertEqual(launcher.active_work(database), [])
                inspect.assert_called_once_with(123, 0)
            self.assertEqual(hashlib.sha256(database.read_bytes()).hexdigest(), before)

    def test_terminal_collector_with_live_or_uninspectable_pid_still_blocks_stop(self):
        with tempfile.TemporaryDirectory() as folder:
            database = Path(folder) / "isolated.db"
            self.collector_receipt_database(database)
            for outcome in (None, PermissionError(), OSError("cannot inspect")):
                with self.subTest(outcome=type(outcome).__name__):
                    with patch.object(launcher.os, "kill", side_effect=outcome):
                        self.assertTrue(launcher.active_work(database))

    def test_collector_exception_requires_every_terminal_receipt_field(self):
        for overrides in (
            {"provider": "PaidBackgroundProvider"}, {"stage": "background"},
            {"status": "RUNNING"}, {"exit_code": 1}, {"exit_code": None},
            {"finished_at": None}, {"pid": None},
        ):
            with self.subTest(overrides=overrides), tempfile.TemporaryDirectory() as folder:
                database = Path(folder) / "isolated.db"
                self.collector_receipt_database(database, **overrides)
                with patch.object(launcher, "process_exited", return_value=True) as inspect:
                    self.assertTrue(launcher.active_work(database))
                    inspect.assert_not_called()

    def test_dead_collector_does_not_hide_paid_or_publishing_unknown_receipts(self):
        with tempfile.TemporaryDirectory() as folder:
            database = Path(folder) / "isolated.db"
            self.collector_receipt_database(database)
            with sqlite3.connect(database) as db:
                db.execute("INSERT INTO processing_runs VALUES ('FAILED', 'UNKNOWN_EXTERNAL_REQUEST', 'PaidVisionProvider', 'vision', 0, 'finished', 456)")
                db.execute("CREATE TABLE publishing_tasks (status TEXT, submission_state TEXT)")
                db.execute("INSERT INTO publishing_tasks VALUES ('WAITING_MANUAL', 'UNKNOWN_EXTERNAL_RESULT')")
            with patch.object(launcher, "process_exited", return_value=True) as inspect:
                blockers = launcher.active_work(database)
                inspect.assert_called_once_with(123)
            self.assertEqual(len(blockers), 2)
            self.assertTrue(any("processing_runs: 1" in row for row in blockers))
            self.assertTrue(any("publishing_tasks: 1" in row for row in blockers))

    def frontend_stop_fixture(self, root, saved_start="日 10月/25 18:51:27 2026"):
        state = root / "state.json"
        launcher.save_state(state, {"root": str(root), "services": [
            {"managed": True, "role": "frontend", "port": 3000,
             "listener": {"pid": 123, "start": saved_start},
             "parent": {"pid": 123, "start": saved_start}}]})
        info = {"pid": 123, "start": "Sun Oct 25 18:51:27 2026",
                "command": "node node_modules/next/dist/bin/next dev",
                "cwd": str(root / "frontend")}
        return state, info

    def test_stop_accepts_localized_receipt_only_for_same_project_service(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            state, info = self.frontend_stop_fixture(root)
            with patch.object(launcher, "WINDOWS", False), patch.object(launcher, "process_info", return_value=info), patch.object(launcher, "listeners", return_value=[]), patch.object(launcher.os, "kill") as kill:
                launcher.stop_services(root, state, lambda _: None)
                kill.assert_called_once_with(123, launcher.signal.SIGTERM)
            self.assertIn("stopped_at", json.loads(state.read_text()))

    def test_stop_refuses_exact_date_mismatch_or_changed_service_ownership(self):
        for change in (
            {"start": "Sun Oct 25 18:51:28 2026"},
            {"start": "Mon Oct 26 18:51:27 2026"},
            {"cwd": "/another-project/frontend"},
            {"command": "python -m http.server"},
        ):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as folder:
                root = Path(folder).resolve()
                state, info = self.frontend_stop_fixture(root)
                info.update(change)
                with patch.object(launcher, "WINDOWS", False), patch.object(launcher, "process_info", return_value=info), patch.object(launcher.os, "kill") as kill:
                    with self.assertRaisesRegex(RuntimeError, "身份改变"):
                        launcher.stop_services(root, state, lambda _: None)
                    kill.assert_not_called()
                self.assertNotIn("stopped_at", json.loads(state.read_text()))

    def active_ai_stop_fixture(self, root, *, frontend_managed=True):
        state, frontend = self.frontend_stop_fixture(root)
        database = root / "active-ai.db"
        with sqlite3.connect(database) as db:
            db.execute("CREATE TABLE processing_runs (status TEXT, provider TEXT)")
            db.execute("INSERT INTO processing_runs VALUES ('RUNNING', 'FactoryAICutout')")
        current = json.loads(state.read_text())
        current["database_path"] = str(database)
        current["services"][0]["managed"] = frontend_managed
        backend = {"managed": True, "role": "backend", "port": 8000,
                   "listener": {"pid": 456, "start": "Sun Oct 25 18:00:00 2026"},
                   "parent": {"pid": 456, "start": "Sun Oct 25 18:00:00 2026"}}
        current["services"].insert(0, backend)
        launcher.save_state(state, current)
        return state, database, frontend, backend

    def test_frontend_only_stop_preserves_running_ai_backend_and_database(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            state, database, frontend, backend = self.active_ai_stop_fixture(root)
            self.assertTrue(launcher.active_work(database))
            database_hash = hashlib.sha256(database.read_bytes()).hexdigest()
            with patch.object(launcher, "WINDOWS", False), patch.object(launcher, "active_work", side_effect=AssertionError("must not inspect production work")), patch.object(launcher.sqlite3, "connect", side_effect=AssertionError("must not open database")), patch.object(launcher, "process_info", return_value=frontend) as inspect, patch.object(launcher, "listeners", return_value=[]) as listeners, patch.object(launcher.os, "kill") as kill:
                launcher.stop_services(root, state, lambda _: None, frontend_only=True)
                inspect.assert_called_once_with(123)
                kill.assert_called_once_with(123, launcher.signal.SIGTERM)
                self.assertTrue(all(call.args == (3000,) for call in listeners.call_args_list))
            after = json.loads(state.read_text())
            self.assertEqual(after["services"][0], backend)
            self.assertTrue(after["services"][0]["managed"])
            self.assertIn("frontend_stopped_at", after)
            self.assertIn("stopped_at", after["services"][1])
            self.assertNotIn("stopped_at", after)
            self.assertEqual(hashlib.sha256(database.read_bytes()).hexdigest(), database_hash)

    def test_normal_stop_still_blocks_running_ai_before_any_process_inspection(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            state, _, _, _ = self.active_ai_stop_fixture(root)
            before = state.read_bytes()
            with patch.object(launcher, "process_info") as inspect, patch.object(launcher.os, "kill") as kill:
                with self.assertRaisesRegex(RuntimeError, "拒绝停止活动生产"):
                    launcher.stop_services(root, state, lambda _: None)
                inspect.assert_not_called()
                kill.assert_not_called()
            self.assertEqual(state.read_bytes(), before)

    def test_frontend_only_stop_still_rejects_changed_frontend_identity(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            state, _, frontend, _ = self.active_ai_stop_fixture(root)
            frontend["start"] = "Sun Oct 25 18:51:28 2026"
            before = state.read_bytes()
            with patch.object(launcher, "WINDOWS", False), patch.object(launcher, "active_work", side_effect=AssertionError("must not inspect production work")), patch.object(launcher, "process_info", return_value=frontend) as inspect, patch.object(launcher.os, "kill") as kill:
                with self.assertRaisesRegex(RuntimeError, "身份改变"):
                    launcher.stop_services(root, state, lambda _: None, frontend_only=True)
                inspect.assert_called_once_with(123)
                kill.assert_not_called()
            self.assertEqual(state.read_bytes(), before)

    def test_frontend_only_never_stops_reused_frontend_or_backend(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            state, _, _, _ = self.active_ai_stop_fixture(root, frontend_managed=False)
            before = state.read_bytes()
            with patch.object(launcher, "active_work", side_effect=AssertionError("must not inspect production work")), patch.object(launcher, "process_info") as inspect, patch.object(launcher.os, "kill") as kill:
                launcher.stop_services(root, state, lambda _: None, frontend_only=True)
                inspect.assert_not_called()
                kill.assert_not_called()
            self.assertEqual(state.read_bytes(), before)

    def test_frontend_only_cli_refuses_start_and_check_before_side_effects(self):
        for action in ("start", "check"):
            with self.subTest(action=action), patch.object(launcher.sys, "argv", ["factory_launcher.py", action, "--frontend-only"]), patch.object(launcher, "load_config") as config, patch.object(launcher.sys, "stderr", io.StringIO()) as stderr:
                with self.assertRaises(SystemExit) as exc:
                    launcher.main()
                self.assertEqual(exc.exception.code, 2)
                self.assertIn("--frontend-only", stderr.getvalue())
                self.assertIn("stop", stderr.getvalue())
                config.assert_not_called()

    def test_frontend_only_cli_dispatches_only_explicit_stop(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            with patch.object(launcher.sys, "argv", ["factory_launcher.py", "stop", "--frontend-only", "--root", str(root)]), patch.object(launcher, "stop_services") as stop, patch.object(launcher, "executable", side_effect=AssertionError("must not inspect services")), patch.object(launcher.sys, "stdout", io.StringIO()):
                self.assertEqual(launcher.main(), 0)
            self.assertEqual(stop.call_args.args[:2], (root, root / "logs/launcher/owned-8000-3000.json"))
            self.assertTrue(stop.call_args.kwargs["frontend_only"])
            self.assertEqual(stop.call_args.kwargs["config"]["backend_port"],8000)

    def test_defaults_are_web_only(self):
        with tempfile.TemporaryDirectory() as folder:
            config = launcher.load_config(Path(folder), None)
            self.assertEqual(config["backend_port"], 8000)
            self.assertEqual(config["frontend_port"], 3000)
            self.assertEqual(config["environment"], "production")
            self.assertEqual(config["execution_mode"], "web_only")
            self.assertEqual(launcher.execution_environment(config), {
                "APP_MODE": "integration", "INTEGRATION_DRY_RUN": "true",
                "PRODUCTION_RECOVERY_ENABLED": "false", "EXTERNAL_RECOVERY_ENABLED": "false"})

    def test_explicit_production_execution_uses_real_collector_and_factory_queue(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "local.json"
            path.write_text(json.dumps({"environment": "production", "execution_mode": "production"}))
            config = launcher.load_config(Path(folder), path)
            self.assertEqual(launcher.execution_environment(config), {
                "APP_MODE": "integration", "INTEGRATION_DRY_RUN": "false",
                "PRODUCTION_RECOVERY_ENABLED": "true", "EXTERNAL_RECOVERY_ENABLED": "false"})

    def test_execution_mode_rejects_unknown_value(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "local.json"
            path.write_text(json.dumps({"execution_mode": "auto"}))
            with self.assertRaisesRegex(ValueError, "execution_mode"):
                launcher.load_config(Path(folder), path)

    def test_acceptance_cannot_enable_real_execution_on_either_platform(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "local.json"
            path.write_text(json.dumps({"environment": "acceptance", "execution_mode": "production"}))
            for windows in (False, True):
                with self.subTest(windows=windows), patch.object(launcher, "WINDOWS", windows):
                    with self.assertRaisesRegex(ValueError, "隔离环境只允许"):
                        launcher.load_config(Path(folder), path)

    def test_windows_defaults_never_target_formal_database_or_storage(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(launcher, "WINDOWS", True):
            config = launcher.load_config(Path(folder), None)
            self.assertEqual(config["environment"], "acceptance")
            self.assertEqual(config["database_path"], "backend/factory.windows-acceptance.db")
            self.assertEqual(config["storage_root"], "storage/windows-acceptance")
            self.assertFalse(config["production_cutover_confirmed"])
            self.assertEqual(config["execution_mode"], "web_only")

    def test_windows_real_execution_still_requires_cutover_confirmation(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(launcher, "WINDOWS", True):
            path = Path(folder) / "local.json"
            path.write_text(json.dumps({"environment": "production", "execution_mode": "production"}))
            with self.assertRaisesRegex(ValueError, "正式切换未确认"):
                launcher.load_config(Path(folder), path)
            path.write_text(json.dumps({"environment": "production", "execution_mode": "production", "production_cutover_confirmed": True}))
            config = launcher.load_config(Path(folder), path)
            self.assertEqual(config["execution_mode"], "production")
            self.assertEqual(config["database_path"], "backend/factory.db")

    def test_explicit_missing_configuration_never_silently_uses_defaults(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(ValueError, "配置不存在"):
                launcher.load_config(Path(folder), Path(folder) / "missing.json")

    def test_windows_production_requires_explicit_cutover_confirmation(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(launcher, "WINDOWS", True):
            path = Path(folder) / "local.json"
            path.write_text(json.dumps({"environment": "production"}))
            with self.assertRaisesRegex(ValueError, "正式切换未确认"):
                launcher.load_config(Path(folder), path)
            path.write_text(json.dumps({"environment": "production", "production_cutover_confirmed": True}))
            self.assertEqual(launcher.load_config(Path(folder), path)["database_path"], "backend/factory.db")

    def test_boolean_is_not_a_port(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "local.json"
            path.write_text(json.dumps({"backend_port": True}))
            with self.assertRaises(ValueError):
                launcher.load_config(Path(folder), path)

    def test_acceptance_rejects_formal_paths_even_when_database_exists(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = {"environment": "acceptance", "database_path": "backend/factory.db", "storage_root": "storage/windows-acceptance"}
            with self.assertRaisesRegex(RuntimeError, "不能指向正式"):
                launcher.runtime_paths(root, config)

    def test_runtime_paths_validate_real_sqlite_copy_and_storage(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "backend").mkdir()
            (root / "storage/windows-acceptance").mkdir(parents=True)
            database = root / "backend/factory.windows-acceptance.db"
            with sqlite3.connect(database) as db:
                for table in ("tasks", "processing_runs", "asset_identities", "collection_identities"):
                    db.execute(f'CREATE TABLE "{table}" (id TEXT PRIMARY KEY)')
            with patch.object(launcher, "WINDOWS", True):
                config = launcher.load_config(root, None)
            self.assertEqual(launcher.runtime_paths(root, config), (database.resolve(), (root / "storage/windows-acceptance").resolve()))

    def test_invalid_foreign_keys_refuse_start_without_modification(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            database = root / "isolated.db"
            with sqlite3.connect(database) as db:
                db.execute('CREATE TABLE parent (id TEXT PRIMARY KEY)')
                db.execute('CREATE TABLE child (parent_id TEXT REFERENCES parent(id))')
                db.execute("INSERT INTO child VALUES ('missing')")
            before = hashlib.sha256(database.read_bytes()).hexdigest()
            with self.assertRaisesRegex(RuntimeError, "foreign_key_check"):
                launcher.runtime_paths(root, {"environment": "acceptance", "database_path": str(database), "storage_root": str(root / "media")})
            self.assertEqual(hashlib.sha256(database.read_bytes()).hexdigest(), before)

    def test_unknown_paid_and_publication_receipts_block_safe_stop(self):
        with tempfile.TemporaryDirectory() as folder:
            database = Path(folder) / "isolated.db"
            with sqlite3.connect(database) as db:
                db.execute("CREATE TABLE processing_runs (status TEXT, error_code TEXT)")
                db.execute("INSERT INTO processing_runs VALUES ('FAILED', 'UNKNOWN_EXTERNAL_REQUEST')")
                db.execute("CREATE TABLE publishing_tasks (status TEXT, submission_state TEXT)")
                db.execute("INSERT INTO publishing_tasks VALUES ('WAITING_MANUAL', 'UNKNOWN_EXTERNAL_RESULT')")
            self.assertEqual(len(launcher.active_work(database)), 2)

    def test_invalid_port_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "local.json"
            path.write_text(json.dumps({"backend_port": -1}))
            with self.assertRaises(ValueError):
                launcher.load_config(Path(folder), path)

    def test_unknown_process_not_owned(self):
        with patch.object(launcher, "WINDOWS", False):
            self.assertFalse(launcher.belongs({"command": "python -m http.server", "cwd": "/tmp"}, Path("/tmp"), "backend"))

    def test_foreign_project_not_owned(self):
        with patch.object(launcher, "WINDOWS", False):
            self.assertFalse(launcher.belongs({"command": "python -m uvicorn app.main:app", "cwd": "/other/backend"}, Path("/tmp/factory"), "backend"))

    def test_windows_requires_project_executable(self):
        with patch.object(launcher, "WINDOWS", True):
            self.assertFalse(launcher.belongs({"command": "C:/Other/python.exe -m uvicorn app.main:app"}, Path("D:/Factory"), "backend"))

    def test_windows_backend_matches_real_executable_not_a_fake_argument(self):
        root = Path("D:/Factory")
        with patch.object(launcher, "WINDOWS", True):
            self.assertTrue(launcher.belongs({"command": r'D:\Factory\backend\.venv\Scripts\python.exe -m uvicorn app.main:app', "executable": r'D:\Factory\backend\.venv\Scripts\python.exe'}, root, "backend"))
            self.assertFalse(launcher.belongs({"command": r'C:\Other\python.exe -m uvicorn app.main:app D:\Factory\backend\.venv\Scripts\python.exe', "executable": r'C:\Other\python.exe'}, root, "backend"))

    def test_windows_next_matches_node_and_project_script(self):
        root = Path("D:/Factory")
        with patch.object(launcher, "WINDOWS", True):
            command = r'"C:\Program Files\nodejs\node.exe" "D:\Factory\frontend\node_modules\next\dist\bin\next" dev'
            self.assertTrue(launcher.belongs({"command": command, "executable": r'C:\Program Files\nodejs\node.exe'}, root, "frontend"))
            self.assertFalse(launcher.belongs({"command": command, "executable": r'C:\Other\malware.exe'}, root, "frontend"))

    def test_windows_venv_redirector_matches_cfg_and_first_interpreter(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(launcher, "WINDOWS", True):
            root = Path(folder)
            (root / "backend/.venv").mkdir(parents=True)
            (root / "backend/.venv/pyvenv.cfg").write_text('home = C:\\Python312\nexecutable = C:\\Python312\\python.exe\n')
            expected = root / "backend/.venv/Scripts/python.exe"
            info = {"pid": 123, "parent": 1, "command": f'"{expected}" -m uvicorn app.main:app --port 8000', "executable": r'C:\Python312\python.exe'}
            self.assertTrue(launcher.belongs(info, root, "backend"))
            for actual in (r'C:\Other\python.exe', r'C:\Python313\python.exe'):
                self.assertFalse(launcher.belongs({**info, "executable": actual}, root, "backend"))

    def test_windows_venv_redirector_does_not_accept_appended_project_arguments(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(launcher, "WINDOWS", True), patch.object(launcher, "process_info", return_value=None):
            root = Path(folder)
            (root / "backend/.venv").mkdir(parents=True)
            (root / "backend/.venv/pyvenv.cfg").write_text('home = C:\\Python312\n')
            project_python = root / "backend/.venv/Scripts/python.exe"
            info = {"pid": 123, "parent": 1, "command": f'C:\\Python312\\python.exe -m uvicorn app.main:app "{project_python}"', "executable": r'C:\Python312\python.exe'}
            self.assertFalse(launcher.belongs(info, root, "backend"))

    def test_windows_venv_redirector_child_requires_verified_project_parent(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(launcher, "WINDOWS", True):
            root = Path(folder)
            (root / "backend/.venv").mkdir(parents=True)
            (root / "backend/.venv/pyvenv.cfg").write_text('home = C:\\Python312\n')
            project_python = root / "backend/.venv/Scripts/python.exe"
            child = {"pid": 123, "parent": 122, "command": r'C:\Python312\python.exe -m uvicorn app.main:app', "executable": r'C:\Python312\python.exe'}
            parent = {"pid": 122, "parent": 121, "command": f'"{project_python}" -m uvicorn app.main:app', "executable": str(project_python)}
            with patch.object(launcher, "process_info", return_value=parent):
                self.assertTrue(launcher.belongs(child, root, "backend"))
            with patch.object(launcher, "process_info", return_value={**parent, "executable": r'C:\Other\python.exe'}):
                self.assertFalse(launcher.belongs(child, root, "backend"))
            with patch.object(launcher, "process_info", return_value=None):
                self.assertFalse(launcher.belongs(child, root, "backend"))

    def test_windows_venv_redirector_refuses_missing_or_conflicting_cfg(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(launcher, "WINDOWS", True):
            root = Path(folder)
            project_python = root / "backend/.venv/Scripts/python.exe"
            info = {"command": f'"{project_python}" -m uvicorn app.main:app', "executable": r'C:\Python312\python.exe'}
            self.assertFalse(launcher.belongs(info, root, "backend"))
            (root / "backend/.venv").mkdir(parents=True)
            (root / "backend/.venv/pyvenv.cfg").write_text('home = C:\\Python312\nexecutable = C:\\Other\\python.exe\n')
            self.assertFalse(launcher.belongs(info, root, "backend"))

    def test_windows_backend_requires_actual_uvicorn_module_position(self):
        root = Path("D:/Factory")
        project_python = str(root / "backend/.venv/Scripts/python.exe")
        with patch.object(launcher, "WINDOWS", True):
            self.assertFalse(launcher.belongs({"executable": project_python, "command": f'"{project_python}" -m http.server uvicorn app.main:app'}, root, "backend"))

    def test_windows_frontend_requires_same_origin_proxy(self):
        base = {"application": "AI Video Factory", "api_origin": "http://127.0.0.1:8000", "api_base_path": "/factory-api", "api_transport": "same-origin"}
        with patch.object(launcher, "WINDOWS", True), patch.object(launcher.HTTP, "open", return_value=io.BytesIO(json.dumps(base).encode())):
            self.assertTrue(launcher.frontend_api_matches("http://127.0.0.1:3000/", 8000))
        absolute = {**base, "api_base_path": "/", "api_transport": "direct"}
        with patch.object(launcher, "WINDOWS", True), patch.object(launcher.HTTP, "open", return_value=io.BytesIO(json.dumps(absolute).encode())):
            self.assertFalse(launcher.frontend_api_matches("http://127.0.0.1:3000/", 8000))
        with patch.object(launcher, "WINDOWS", False), patch.object(launcher.HTTP, "open", return_value=io.BytesIO(json.dumps(absolute).encode())):
            self.assertTrue(launcher.frontend_api_matches("http://127.0.0.1:3000/", 8000))

    def test_windows_backend_reuse_rejects_recovery_consumers(self):
        database = Path("D:/Factory/backend/factory.windows-acceptance.db")
        data = {"database_identity": hashlib.sha256(str(database).encode()).hexdigest(), "app_mode": "integration", "integration_dry_run": True,
                "production_execution_enabled": False, "external_recovery_enabled": False}
        with patch.object(launcher, "WINDOWS", True), patch.object(launcher.HTTP, "open", return_value=io.BytesIO(json.dumps(data).encode())):
            self.assertTrue(launcher.backend_database_matches("http://127.0.0.1:8000/api/health", {"pid": 123}, database))
        for key in ("production_execution_enabled", "external_recovery_enabled"):
            unsafe = {**data, key: True}
            with self.subTest(key=key), patch.object(launcher, "WINDOWS", True), patch.object(launcher.HTTP, "open", return_value=io.BytesIO(json.dumps(unsafe).encode())):
                self.assertFalse(launcher.backend_database_matches("http://127.0.0.1:8000/api/health", {"pid": 123}, database))

    def test_backend_reuse_requires_exact_execution_mode_on_both_platforms(self):
        database = Path("/factory/backend/factory.db")
        base = {"database_identity": hashlib.sha256(str(database).encode()).hexdigest(), "app_mode": "integration",
                "integration_dry_run": True, "production_execution_enabled": False, "external_recovery_enabled": False}
        for windows in (False, True):
            with self.subTest(windows=windows), patch.object(launcher, "WINDOWS", windows):
                with patch.object(launcher.HTTP, "open", return_value=io.BytesIO(json.dumps(base).encode())):
                    self.assertTrue(launcher.backend_database_matches("http://127.0.0.1:8000/api/health", {"pid": 123}, database))
                with patch.object(launcher.HTTP, "open", return_value=io.BytesIO(json.dumps(base).encode())):
                    self.assertFalse(launcher.backend_database_matches("http://127.0.0.1:8000/api/health", {"pid": 123}, database, "production"))
                live = {**base, "integration_dry_run": False, "production_execution_enabled": True}
                with patch.object(launcher.HTTP, "open", return_value=io.BytesIO(json.dumps(live).encode())):
                    self.assertTrue(launcher.backend_database_matches("http://127.0.0.1:8000/api/health", {"pid": 123}, database, "production"))
                with patch.object(launcher.HTTP, "open", return_value=io.BytesIO(json.dumps(live).encode())):
                    self.assertFalse(launcher.backend_database_matches("http://127.0.0.1:8000/api/health", {"pid": 123}, database))
                unsafe = {**live, "external_recovery_enabled": True}
                with patch.object(launcher.HTTP, "open", return_value=io.BytesIO(json.dumps(unsafe).encode())):
                    self.assertFalse(launcher.backend_database_matches("http://127.0.0.1:8000/api/health", {"pid": 123}, database, "production"))

    def test_backend_reuse_rejects_unverifiable_execution_flags(self):
        database = Path("/factory/backend/factory.db")
        data = {"database_identity": hashlib.sha256(str(database).encode()).hexdigest()}
        with patch.object(launcher, "WINDOWS", False), patch.object(launcher.HTTP, "open", return_value=io.BytesIO(json.dumps(data).encode())):
            self.assertFalse(launcher.backend_database_matches("http://127.0.0.1:8000/api/health", {"pid": 123}, database))

    def test_execution_change_never_changes_publication_or_description_authorization(self):
        config = {"execution_mode": "production"}
        env = {"VIDEO_PUBLISH_CONFIG": "/private/unchanged.yaml", "VIDEO_PUBLISH_ALLOW_PUBLISH": "false"}
        env.update(launcher.execution_environment(config))
        self.assertEqual(env["VIDEO_PUBLISH_CONFIG"], "/private/unchanged.yaml")
        self.assertEqual(env["VIDEO_PUBLISH_ALLOW_PUBLISH"], "false")
        self.assertFalse(any("DESCRIPTION" in key or "ALLOW_PUBLISH" in key for key in launcher.execution_environment(config)))

    def test_port_diagnostics_redact_known_credentials(self):
        text = launcher.redacted_command({"command": "python server.py --api-key secret123 --token=secret456 --password 'secret 789' https://user:pass@example.com sk-projectABC"})
        for secret in ("secret123", "secret456", "secret 789", "user:pass", "sk-projectABC"):
            self.assertNotIn(secret, text)
        self.assertIn("[REDACTED]", text)

    def test_port_diagnostics_hide_opaque_arguments_not_only_known_key_names(self):
        text = launcher.redacted_command({"command": "python custom_server.py opaque-credential --random-option totally-unknown-secret --port 3000"})
        self.assertNotIn("opaque-credential", text)
        self.assertNotIn("totally-unknown-secret", text)
        self.assertIn("--port 3000", text)

    def test_stop_does_not_touch_reused_services(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            state = root / "state.json"
            launcher.save_state(state, {"root": str(root), "services": [{"managed": False, "role": "backend", "listener": {"pid": 123}}]})
            with patch.object(launcher.os, "kill") as kill:
                launcher.stop_services(root, state, lambda text: None)
                kill.assert_not_called()

    def test_pid_reuse_does_not_signal(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            state = root / "state.json"
            launcher.save_state(state, {"root": str(root), "services": [{"managed": True, "role": "frontend", "listener": {"pid": 123, "start": "old"}, "parent": {"pid": 123, "start": "old"}}]})
            with patch.object(launcher, "process_info", return_value={"pid": 123, "start": "new"}), patch.object(launcher.os, "kill") as kill:
                with self.assertRaises(RuntimeError):
                    launcher.stop_services(root, state, lambda text: None)
                kill.assert_not_called()


if __name__ == "__main__":
    unittest.main()
