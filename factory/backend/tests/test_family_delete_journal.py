import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from app.integrations.asset_registry import AssetRegistry, file_hash
import test_asset_deletion as fixtures


class FamilyDeleteJournalTests(unittest.TestCase):
    add_asset = fixtures.AssetDeletionTests.add_asset
    family_plan = fixtures.AssetDeletionTests.family_plan
    remove_family = fixtures.AssetDeletionTests.remove_family

    def setUp(self):
        fixtures.AssetDeletionTests.setUp(self)
        self.writers = patch.object(AssetRegistry, "_file_writers", return_value=[])
        self.writers.start()

    def tearDown(self):
        self.writers.stop()
        fixtures.AssetDeletionTests.tearDown(self)

    def fixture(self, count=3):
        directory = self.settings.storage_root / self.task["id"] / "run-family-journal"
        directory.mkdir(parents=True)
        output = directory / "Composite.mp4"
        output.write_bytes(b"UNIT_MEDIA")
        for index in range(count):
            (directory / (str(index) + ".txt")).write_text("UNIT_EVIDENCE")
        manifest = directory / "manifest.json"
        manifest.write_text(json.dumps({"schema": "factory.manual-composition.v1", "task_id": self.task["id"],
            "processing_run_id": directory.name, "output_path": str(output), "output_sha256": file_hash(output)}))
        asset, _ = self.add_asset("unit-family-journal", "compose", path=output,
            reference={"processing_run_id": directory.name, "manifest_path": str(manifest)})
        plan = self.family_plan([asset["id"]])
        self.assertTrue(plan["can_delete"], plan["reasons"])
        self.assertGreaterEqual(plan["file_count"], count + 2)
        return asset, plan

    def test_many_files_write_one_complete_durable_intent_before_first_move(self):
        asset, plan = self.fixture(350)
        opened, checked = [], []
        original_open, original_replace = Path.open, os.replace

        def watch_open(path, mode="r", *args, **kwargs):
            if path.name == "deletion.json" and any(flag in mode for flag in "wxa"):
                opened.append(str(path))
            return original_open(path, mode, *args, **kwargs)

        def watch_replace(source, target):
            target = Path(target)
            if ".asset-delete" in target.parts and target.name.isdigit():
                if not checked:
                    journal = json.loads((target.parent / "deletion.json").read_text())
                    expected = [{"source": row["path"], "target": str(target.parent / str(index))}
                        for index, row in enumerate(plan["files"]) if row["exists"] and row["action"] == "DELETE"]
                    self.assertEqual(journal["moves"], expected)
                    self.assertEqual(journal["moves_are"], "DECLARED_CHECK_TARGET_EXISTENCE")
                checked.append(str(source))
            return original_replace(source, target)

        with patch.object(Path, "open", new=watch_open), patch("app.integrations.asset_registry.os.replace", side_effect=watch_replace):
            response = self.remove_family(plan)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "DELETED")
        self.assertEqual(len(opened), 1, "large plans must not rewrite a growing journal for every file")
        self.assertEqual(len(checked), plan["file_count"])
        self.assertIsNone(self.repository.read_asset(asset["id"]))

    def test_mid_staging_failure_restores_only_actual_moves_and_keeps_records(self):
        asset, plan = self.fixture()
        original_replace = os.replace
        seen = []

        def fail_third(source, target):
            if ".asset-delete" in Path(target).parts:
                seen.append(str(source))
                if len(seen) == 3:
                    raise PermissionError("UNIT_STAGING_FAILURE")
            return original_replace(source, target)

        with patch("app.integrations.asset_registry.os.replace", side_effect=fail_third):
            response = self.remove_family(plan)
        self.assertEqual(response.status_code, 500)
        self.assertIsNotNone(self.repository.read_asset(asset["id"]))
        self.assertTrue(all(Path(row["path"]).is_file() for row in plan["files"] if row["exists"]))
        self.assertFalse(list((self.settings.storage_root / ".asset-delete").glob("*/deletion.json")))

    def test_journal_flush_failure_performs_no_move_or_record_delete(self):
        asset, plan = self.fixture()
        with patch("app.integrations.asset_registry.os.fsync", side_effect=OSError("UNIT_FSYNC_FAILURE")), \
                patch("app.integrations.asset_registry.os.replace") as move:
            response = self.remove_family(plan)
        self.assertEqual(response.status_code, 500)
        move.assert_not_called()
        self.assertIsNotNone(self.repository.read_asset(asset["id"]))
        self.assertTrue(all(Path(row["path"]).is_file() for row in plan["files"] if row["exists"]))

    def test_failed_rollback_keeps_full_intent_but_only_existing_targets_need_recovery(self):
        asset, plan = self.fixture()
        original_replace = os.replace
        staged = []

        def fail_stage_and_restore(source, target):
            source, target = Path(source), Path(target)
            if ".asset-delete" in source.parts:
                raise PermissionError("UNIT_RESTORE_FAILURE")
            if ".asset-delete" in target.parts:
                if staged:
                    raise PermissionError("UNIT_STAGING_FAILURE")
                staged.append(str(target))
            return original_replace(source, target)

        with patch("app.integrations.asset_registry.os.replace", side_effect=fail_stage_and_restore):
            response = self.remove_family(plan)
        self.assertEqual(response.status_code, 500)
        failure = response.json()["detail"]
        journal = json.loads(Path(failure["recovery_manifest"]).read_text())
        self.assertEqual(len(journal["moves"]), plan["file_count"])
        self.assertEqual([row["target"] for row in journal["moves"] if Path(row["target"]).exists()], staged)
        self.assertIsNotNone(self.repository.read_asset(asset["id"]))

    def test_existing_quarantine_is_not_overwritten_or_cleaned_by_new_request(self):
        asset, plan = self.fixture()
        existing = self.settings.storage_root / ".asset-delete" / "audit-unit-journal-collision"
        existing.mkdir(parents=True)
        (existing / "deletion.json").write_text("previous recovery proof")
        with patch("app.integrations.asset_registry.new_id", return_value=existing.name), \
                patch("app.integrations.asset_registry.os.replace") as move:
            response = self.remove_family(plan)
        self.assertEqual(response.status_code, 500)
        move.assert_not_called()
        self.assertEqual((existing / "deletion.json").read_text(), "previous recovery proof")
        self.assertIsNotNone(self.repository.read_asset(asset["id"]))


if __name__ == "__main__":
    unittest.main()
