import importlib.util
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


ENTRY = Path(__file__).resolve().parents[2] / "scripts/shadowbot_factory_task.py"


class RPAMacMigrationTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("rpa_mac_entry_under_test", ENTRY)
        self.entry = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.entry)

    def test_import_does_not_claim_or_generate_any_task(self):
        spec = importlib.util.spec_from_file_location("rpa_mac_entry_import_check", ENTRY)
        entry = importlib.util.module_from_spec(spec)
        with patch("importlib.util.spec_from_file_location") as load_handler:
            spec.loader.exec_module(entry)
        load_handler.assert_not_called()

    def test_each_call_loads_changed_local_handler_without_claiming_work_on_import(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(self.entry.Path,"home",return_value=Path(directory)):
            path=Path(directory)/"AI_Video_Factory/backend/app/integrations/factory_shadowbot_chatgpt.py"
            path.parent.mkdir(parents=True)
            path.write_text("version = 1\n")
            first=self.entry._load_factory()
            path.write_text("version = 222\n")
            second=self.entry._load_factory()
            self.assertEqual((first.version,second.version),(1,222))

    def test_old_queue_argument_uses_only_current_factory_queue(self):
        factory = SimpleNamespace(rpa_storage_root=lambda: Path("/local/Factory/storage/rpa"),
                                  next_request=Mock(return_value="/local/current-request.json"))
        with patch.object(self.entry, "_load_factory", return_value=factory):
            actual = self.entry.next_request("/Users/old-machine/AI_Video_Factory/storage/rpa/rpa_queue")
        self.assertEqual(actual, "/local/current-request.json")
        factory.next_request.assert_called_once_with("/local/Factory/storage/rpa/rpa_queue")

    def test_background_call_preserves_exact_request_identity_path(self):
        factory = SimpleNamespace(main=Mock(return_value="completed"))
        with patch.object(self.entry, "_load_factory", return_value=factory):
            self.assertEqual(self.entry.generate_background("/local/exact/background_image_request.json"), "completed")
        factory.main.assert_called_once_with({"request_path": "/local/exact/background_image_request.json"})

    def test_main_preserves_arguments_without_rewriting_or_submitting_extra_work(self):
        factory = SimpleNamespace(main=Mock(return_value="probe-result"))
        args = {"action": "probe", "request_path": "/local/probe.json"}
        with patch.object(self.entry, "_load_factory", return_value=factory):
            self.assertEqual(self.entry.main(args), "probe-result")
        factory.main.assert_called_once_with(args)

    def test_missing_local_handler_is_explicit_and_not_a_cloud_permission_bypass(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(self.entry.Path, "home", return_value=Path(directory)):
            with self.assertRaisesRegex(FileNotFoundError, "FACTORY_RPA_HANDLER_MISSING"):
                self.entry._load_factory()


if __name__ == "__main__":
    unittest.main()
