import hashlib
import json
import os
import unittest
from copy import deepcopy
from unittest.mock import patch

from sqlalchemy.orm import Session

from app import models as m
from app.domain import now
from app.integrations.asset_registry import AssetRegistry, file_hash
import test_asset_deletion as fixtures


class StaleSourceFamilyDeletionTests(unittest.TestCase):
    add_asset = fixtures.AssetDeletionTests.add_asset
    family_plan = fixtures.AssetDeletionTests.family_plan
    remove_family = fixtures.AssetDeletionTests.remove_family

    def setUp(self):
        fixtures.AssetDeletionTests.setUp(self)
        self.settings.legacy_tiktok_auto_root = self.root / "legacy"
        self.writer_probe = patch.object(AssetRegistry, "_file_writers", return_value=[])
        self.writer_probe.start()

    def tearDown(self):
        self.writer_probe.stop()
        fixtures.AssetDeletionTests.tearDown(self)

    def same_path_sources(self, replacement=b"C" * 24):
        path = self.root / "legacy" / "downloads" / "same-title.mp4"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"A" * 24)
        first, _ = self.add_asset("unit-stale-a", "source", path=path)
        task_a = self.task
        task_b = {**deepcopy(task_a), "id": "unit-second-source-task", "context": {}}
        self.repository.mutate(lambda state: state["tasks"].append(task_b))
        self.task = task_b
        path.write_bytes(b"B" * 24)
        second, _ = self.add_asset("unit-stale-b", "source", path=path)
        self.task = task_a
        with Session(self.repository.engine) as session:
            for asset in (first, second):
                source = m.SourceVideo(id="source-" + asset["id"], task_id=asset["task_id"],
                    original_filename=path.name, external_path=str(path), sha256=asset["sha256"],
                    fps=30, width=1080, height=1920, duration=1, codec="UNIT", views=1, likes=1)
                session.add(source)
                session.flush()
                session.get(m.Task, asset["task_id"]).source_video_id = source.id
                session.add(m.Review(id="review-" + asset["id"], task_id=asset["task_id"],
                    asset_id=asset["id"], status="pending", issues=["WATERMARK_UNVERIFIED"], note="UNIT_ONLY"))
            session.commit()
        path.write_bytes(replacement)
        return first, second, path

    def assert_records_present(self, *assets):
        for asset in assets:
            self.assertIsNotNone(self.repository.read_asset(asset["id"]))

    def test_two_stale_sources_remove_exact_records_and_keep_replacement_bytes(self):
        first, second, path = self.same_path_sources()
        selected_task = self.task
        self.task = {**deepcopy(selected_task), "id": "unit-unrelated-source-task", "source_video_id": None, "context": {}}
        self.repository.mutate(lambda state: state["tasks"].append(self.task))
        unrelated, other_path = self.add_asset("unit-unrelated-same-keyword", "source")
        self.task = selected_task
        plan = self.family_plan([first["id"]])
        self.assertTrue(plan["can_delete"], plan)
        self.assertEqual(set(plan["expanded_asset_ids"]), {first["id"], second["id"]})
        self.assertEqual(set(plan["affected_task_ids"]), {first["task_id"], second["task_id"]})
        self.assertEqual(plan["record_actions"]["reviews:DELETE"], 2)
        self.assertEqual(plan["record_actions"]["source_videos:DELETE"], 2)
        self.assertEqual(plan["file_count"], 0)
        self.assertEqual(plan["bytes_to_release"], 0)
        self.assertEqual(plan["retained_identity_mismatch_bytes"], 24)
        kept = plan["files"][0]
        self.assertEqual(kept["action"], "KEEP_IDENTITY_MISMATCH_FILE")
        self.assertEqual(kept["actual_sha256"], hashlib.sha256(b"C" * 24).hexdigest())
        self.assertEqual(set(kept["recorded_sha256s"]), {first["sha256"], second["sha256"]})
        self.assertEqual({row["asset_id"]: row["sha256"] for row in kept["recorded_asset_sha256s"]},
            {first["id"]: first["sha256"], second["id"]: second["sha256"]})
        self.assertEqual({row["asset_id"] for row in plan["remaining_external_media"]}, {first["id"], second["id"]})
        response = self.remove_family(plan)
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["status"], "DELETED")
        self.assertEqual(result["released_bytes"], 0)
        self.assertTrue(result["identity_mismatch_files_preserved"])
        self.assertEqual(result["retained_identity_mismatch_bytes"], 24)
        self.assertEqual(result["preserved_identity_mismatch_files"], [{"path": str(path),
            "actual_sha256": kept["actual_sha256"], "preserved": True}])
        self.assertEqual(path.read_bytes(), b"C" * 24)
        for asset in (first, second):
            self.assertIsNone(self.repository.read_asset(asset["id"]))
            task = self.repository.read_task(asset["task_id"])
            self.assertEqual(task["status"], "CANCELLED")
            self.assertIsNone(task["source_video_id"])
            with Session(self.repository.engine) as session:
                self.assertIsNone(session.get(m.Review, "review-" + asset["id"]))
                self.assertIsNone(session.get(m.SourceVideo, "source-" + asset["id"]))
        self.assert_records_present(unrelated)
        self.assertTrue(other_path.exists())
        with Session(self.repository.engine) as session:
            audit = json.loads(session.get(m.AuditLog, result["audit_id"]).message)
            self.assertEqual(audit["files"][0]["actual_sha256"], kept["actual_sha256"])
            self.assertTrue(audit["result"]["identity_mismatch_files_preserved"])

    def test_actual_hash_changes_fingerprint_even_when_size_and_mtime_are_unchanged(self):
        first, second, path = self.same_path_sources()
        plan = self.family_plan([first["id"]])
        stat = path.stat()
        path.write_bytes(b"D" * 24)
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        response = self.remove_family(plan)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"]["code"], "DELETE_PLAN_CHANGED")
        self.assert_records_present(first, second)
        self.assertEqual(path.read_bytes(), b"D" * 24)

    def test_stale_only_deletion_preserves_matching_owner_and_file(self):
        first, current, path = self.same_path_sources(replacement=b"B" * 24)
        before = self.repository.read_task(current["task_id"])
        plan = self.family_plan([first["id"]])
        self.assertTrue(plan["can_delete"], plan)
        self.assertEqual(plan["expanded_asset_ids"], [first["id"]])
        self.assertEqual(plan["affected_task_ids"], [first["task_id"]])
        self.assertEqual(plan["files"][0]["action"], "KEEP_IDENTITY_MISMATCH_FILE")
        self.assertEqual(plan["files"][0]["recorded_asset_sha256s"], [{"asset_id": first["id"], "sha256": first["sha256"]}])
        response = self.remove_family(plan)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(self.repository.read_asset(first["id"]))
        self.assert_records_present(current)
        self.assertEqual(self.repository.read_task(current["task_id"]), before)
        self.assertEqual(file_hash(path), current["sha256"])

    def test_joint_selection_deletes_verified_current_file_and_both_records(self):
        stale, current, path = self.same_path_sources(replacement=b"B" * 24)
        plan = self.family_plan([stale["id"], current["id"]])
        self.assertTrue(plan["can_delete"], plan)
        self.assertEqual(plan["files"][0]["action"], "DELETE")
        self.assertEqual(plan["files"][0]["sha256"], current["sha256"])
        self.assertEqual(plan["file_count"], 1)
        response = self.remove_family(plan)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(path.exists())
        self.assertIsNone(self.repository.read_asset(stale["id"]))
        self.assertIsNone(self.repository.read_asset(current["id"]))

    def test_current_only_deletion_does_not_claim_stale_source_record(self):
        stale, current, path = self.same_path_sources(replacement=b"B" * 24)
        plan = self.family_plan([current["id"]])
        self.assertTrue(plan["can_delete"], plan)
        self.assertEqual(plan["expanded_asset_ids"], [current["id"]])
        self.assertEqual(plan["files"][0]["action"], "DELETE")
        response = self.remove_family(plan)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(path.exists())
        self.assert_records_present(stale)
        with Session(self.repository.engine) as session:
            self.assertIsNotNone(session.get(m.SourceVideo, "source-" + stale["id"]))

    def test_non_source_mismatch_is_still_blocked(self):
        asset, path = self.add_asset("unit-stale-background", "background",
            path=self.root / "legacy" / "downloads" / "background.mp4")
        path.write_bytes(b"CHANGED_BACKGROUND")
        plan = self.family_plan([asset["id"]])
        self.assertIn("MEDIA_IDENTITY_MISMATCH", plan["reasons"])
        self.assertEqual(self.remove_family(plan).status_code, 409)
        self.assert_records_present(asset)

    def test_non_source_shared_owner_blocks_source_exception(self):
        first, second, path = self.same_path_sources()
        peer, _ = self.add_asset("unit-shared-background", "background", path=path)
        plan = self.family_plan([first["id"]])
        self.assertIn("MEDIA_IDENTITY_MISMATCH", plan["reasons"])
        self.assertEqual(self.remove_family(plan).status_code, 409)
        self.assert_records_present(first, second, peer)

    def test_auxiliary_hash_mismatch_does_not_become_retained_primary(self):
        first, second, path = self.same_path_sources()
        alpha = path.parent / "Alpha.mkv"
        alpha.write_bytes(b"ORIGINAL_ALPHA")
        digest = file_hash(alpha)
        self.repository.mutate(lambda state: next(row for row in state["assets"] if row["id"] == first["id"])
            .update(legacy_reference={"alpha_path": str(alpha), "alpha_sha256": digest}))
        alpha.write_bytes(b"REPLACED_ALPHA")
        plan = self.family_plan([first["id"]])
        self.assertIn("MEDIA_IDENTITY_MISMATCH", plan["reasons"])
        self.assertEqual(self.remove_family(plan).status_code, 409)
        self.assert_records_present(first, second)
        self.assertTrue(alpha.exists())

    def test_unapproved_external_root_remains_blocked(self):
        asset, path = self.add_asset("unit-unapproved-stale-source", "source", path=self.root / "elsewhere" / "source.mp4")
        path.write_bytes(b"CHANGED")
        plan = self.family_plan([asset["id"]])
        self.assertIn("EXTERNAL_FILE_OWNERSHIP_UNVERIFIED", plan["reasons"])
        self.assertEqual(self.remove_family(plan).status_code, 409)
        self.assert_records_present(asset)

    def test_symlinked_external_primary_remains_blocked(self):
        target = self.root / "legacy" / "downloads" / "target.mp4"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"ORIGINAL")
        linked = target.parent / "linked.mp4"
        linked.symlink_to(target)
        asset, _ = self.add_asset("unit-stale-symlink", "source", path=linked)
        target.write_bytes(b"CHANGED")
        plan = self.family_plan([asset["id"]])
        self.assertIn("SYMLINK_FILE_PROTECTED", plan["reasons"])
        self.assertEqual(self.remove_family(plan).status_code, 409)
        self.assert_records_present(asset)
        self.assertEqual(target.read_bytes(), b"CHANGED")

    def test_missing_registered_hash_does_not_enable_cleanup(self):
        first, second, path = self.same_path_sources()
        self.repository.mutate(lambda state: next(row for row in state["assets"] if row["id"] == first["id"]).update(sha256=None))
        plan = self.family_plan([first["id"]])
        self.assertIn("EXTERNAL_FILE_OWNERSHIP_UNVERIFIED", plan["reasons"])
        self.assertEqual(self.remove_family(plan).status_code, 409)
        self.assert_records_present(first, second)

    def test_active_owner_prevents_all_stale_registration_deletion(self):
        first, second, path = self.same_path_sources()
        self.repository.mutate(lambda state: state["runs"].append({"id": "unit-active-source-run", "task_id": second["task_id"],
            "stage": "cutout", "status": "running", "progress": 8, "logs": [], "created_at": now(), "provider": "UNIT_TEST_ONLY"}))
        plan = self.family_plan([first["id"]])
        self.assertIn("RUNNING", plan["reasons"])
        self.assertEqual(self.remove_family(plan).status_code, 409)
        self.assert_records_present(first, second)
        self.assertEqual(path.read_bytes(), b"C" * 24)

    def test_valid_external_primary_keeps_normal_actual_delete_behavior(self):
        asset, path = self.add_asset("unit-valid-external-source", "source",
            path=self.root / "legacy" / "downloads" / "valid.mp4")
        plan = self.family_plan([asset["id"]])
        self.assertTrue(plan["can_delete"], plan)
        self.assertEqual(plan["files"][0]["action"], "DELETE")
        self.assertEqual(plan["retained_identity_mismatch_bytes"], 0)
        response = self.remove_family(plan)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["released_bytes"], asset["size"])
        self.assertEqual(response.json()["preserved_identity_mismatch_files"], [])
        self.assertFalse(path.exists())

    def test_retained_file_change_during_transaction_rolls_back_registry_cleanup(self):
        first, second, path = self.same_path_sources()
        plan = self.family_plan([first["id"]])
        original = AssetRegistry._preserved_identity_mismatch_files

        def changed(files):
            path.write_bytes(b"D" * 24)
            return original(files)

        with patch.object(AssetRegistry, "_preserved_identity_mismatch_files", side_effect=changed):
            response = self.remove_family(plan)
        self.assertEqual(response.status_code, 500, response.text)
        self.assertEqual(response.json()["detail"]["code"], "ASSET_FAMILY_DELETE_FAILED")
        self.assert_records_present(first, second)
        self.assertEqual(path.read_bytes(), b"D" * 24)


if __name__ == "__main__":
    unittest.main()
