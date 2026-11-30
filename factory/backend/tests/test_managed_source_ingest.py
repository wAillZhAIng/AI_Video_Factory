import copy
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor

from app.integrations.source_snapshot import freeze_source, verify_snapshot, SourceSnapshotError


class ManagedSourceIngestTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="factory-managed-source-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.settings = SimpleNamespace(storage_root=self.root / "factory", legacy_tiktok_auto_root=self.root / "legacy")
        self.origin = self.root / "legacy/downloads/same title.mp4"
        self.origin.parent.mkdir(parents=True)

    def fixture(self, task_id="first", video_id="101", content=b"verified-video-one", run_id="original-run"):
        self.origin.write_bytes(content)
        metadata = {"path": str(self.origin), "sha256": hashlib.sha256(content).hexdigest(),
            "file_size": len(content), "mtime_ns": self.origin.stat().st_mtime_ns,
            "verified": True, "full_decode_verified": True,
            "download_verification": {"task_id": "vidbee-" + video_id, "status": "completed", "association": "same_file"}}
        context = {"task_id": task_id, "project_id": "project", "context_id": "context-" + task_id}
        result = {**context, "video_id": video_id, "video_url": "https://www.tiktok.com/@unit/video/" + video_id,
            "legacy_vidbee_task_id": "vidbee-" + video_id, "download_status": "completed", "source_asset_metadata": metadata}
        task = {"id": task_id, "project_id": "project", "context": {"task_context": context}, "collector_result": copy.deepcopy(result)}
        result_path = self.settings.storage_root / "projects/project/tasks" / task_id / "metadata" / run_id / "collector-result.json"
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_text(json.dumps(result))
        return task, result, run_id

    @staticmethod
    def asset(task, result, metadata):
        return {"id": "source-" + task["id"], "task_id": task["id"], "sha256": metadata["sha256"],
            "size": metadata["file_size"], "external_path": metadata["path"], "storage_path": metadata["path"],
            "legacy_video_id": result["video_id"], "legacy_context_id": result["context_id"],
            "source_url": result["video_url"], "probe_metadata": metadata}

    @staticmethod
    def runs(task, run):
        return [{"id": run, "task_id": task["id"], "provider": "LegacyCollectorAdapter", "status": "success", "exit_code": 0, "pid": 123}]

    def test_same_filename_isolated_by_task_and_hash_and_old_video_survives_overwrite(self):
        a, ar, run = self.fixture()
        am = freeze_source(self.settings, a, run, ar)
        a_bytes = Path(am["path"]).read_bytes()
        b, br, brun = self.fixture("second", "102", b"verified-video-two")
        bm = freeze_source(self.settings, b, brun, br)
        self.assertNotEqual(am["path"], bm["path"])
        self.assertEqual(Path(am["path"]).read_bytes(), a_bytes)
        self.assertEqual(Path(bm["path"]).read_bytes(), b"verified-video-two")
        self.assertEqual(self.origin.read_bytes(), b"verified-video-two")
        verified = verify_snapshot(self.settings, a, self.asset(a, ar, am), self.runs(a, run))
        self.assertEqual(verified["run"]["id"], run)

    def test_same_identity_replay_reuses_immutable_file_and_proof(self):
        task, result, run = self.fixture()
        first = freeze_source(self.settings, task, run, result)
        inode = Path(first["path"]).stat().st_ino
        proof_bytes = Path(first["source_snapshot"]["path"]).read_bytes()
        again = freeze_source(self.settings, task, run, result)
        self.assertEqual(first, again)
        self.assertEqual(Path(again["path"]).stat().st_ino, inode)
        self.assertEqual(Path(first["source_snapshot"]["path"]).read_bytes(), proof_bytes)

    def test_simultaneous_same_identity_capture_converges_without_replacing_media_or_proof(self):
        task, result, run = self.fixture()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: freeze_source(self.settings, task, run, result), range(2)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(Path(results[0]["path"]).read_bytes(), self.origin.read_bytes())
        self.assertEqual(len(list((Path(results[0]["path"]).parent).iterdir())), 1)

    def test_copy_time_origin_mutation_never_commits_target(self):
        task, result, run = self.fixture()
        real_fsync = os.fsync
        def changed(fd):
            real_fsync(fd)
            self.origin.write_bytes(b"changed-during-copy")
        with patch("app.integrations.source_snapshot.os.fsync", side_effect=changed):
            with self.assertRaisesRegex(SourceSnapshotError, "COPY_CHANGED"):
                freeze_source(self.settings, task, run, result)
        source_root = self.settings.storage_root / "projects/project/tasks/first/source"
        self.assertFalse(list(source_root.rglob("Original*")))
        self.assertFalse(list(source_root.rglob(".source-*")))

    def test_corrupt_existing_target_is_not_overwritten_or_silently_adopted(self):
        task, result, run = self.fixture()
        metadata = freeze_source(self.settings, task, run, result)
        target = Path(metadata["path"])
        target.chmod(0o600)
        target.write_bytes(b"corrupt-copy")
        with self.assertRaisesRegex(SourceSnapshotError, "EXISTING_MEDIA_CHANGED"):
            freeze_source(self.settings, task, run, result)
        self.assertEqual(target.read_bytes(), b"corrupt-copy")

    def test_changed_proof_raw_receipt_or_run_is_rejected(self):
        task, result, run = self.fixture()
        metadata = freeze_source(self.settings, task, run, result)
        asset = self.asset(task, result, metadata)
        proof = Path(metadata["source_snapshot"]["path"])
        original = proof.read_bytes()
        proof.write_text("{}")
        with self.assertRaisesRegex(SourceSnapshotError, "PROOF_CHANGED"):
            verify_snapshot(self.settings, task, asset, self.runs(task, run))
        proof.write_bytes(original)
        result_path = proof.with_name("collector-result.json")
        receipt = result_path.read_bytes()
        result_path.write_text("{}")
        with self.assertRaisesRegex(SourceSnapshotError, "IDENTITY_CHANGED"):
            verify_snapshot(self.settings, task, asset, self.runs(task, run))
        result_path.write_bytes(receipt)
        invalid_run = self.runs(task, run)
        invalid_run[0]["status"] = "failed"
        with self.assertRaisesRegex(SourceSnapshotError, "NOT_SUCCESSFUL"):
            verify_snapshot(self.settings, task, asset, invalid_run)

    def test_untrusted_or_symlink_origin_and_incomplete_decode_are_rejected(self):
        task, result, run = self.fixture()
        result["source_asset_metadata"]["full_decode_verified"] = False
        with self.assertRaisesRegex(SourceSnapshotError, "VERIFICATION_REQUIRED"):
            freeze_source(self.settings, task, run, result)
        result["source_asset_metadata"]["full_decode_verified"] = True
        real = self.origin.with_name("real.mp4")
        self.origin.rename(real)
        self.origin.symlink_to(real)
        with self.assertRaisesRegex(SourceSnapshotError, "SYMLINK"):
            freeze_source(self.settings, task, run, result)


if __name__ == "__main__":
    unittest.main()
