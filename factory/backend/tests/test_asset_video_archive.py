"""Asset library archive ordering, file integrity, and retry behavior."""
import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from app.integrations.asset_video_archive import AssetVideoArchive


class AssetVideoArchiveTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.storage = Path(temporary.name).resolve() / "storage"
        self.storage.mkdir()
        self.root = self.storage.parent / "video"
        self.assets = []
        self.files = {}
        self.repository = Mock()
        self.repository.read_assets.side_effect = lambda **_: self.assets[:]
        self.registry = Mock(settings=SimpleNamespace(storage_root=self.storage))
        self.registry.content.side_effect = lambda identifier: (self.files[identifier], "video/mp4")

    def asset(self, identifier, kind, created_at, data, *, suffix=".mp4", status="READY"):
        path = self.storage / (identifier + suffix)
        path.write_bytes(data)
        self.assets.append({"id": identifier, "type": kind, "created_at": created_at, "status": status,
                            "registry_status": "registered", "storage_path": str(path),
                            "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
        self.files[identifier] = path
        return path

    def archive(self):
        return AssetVideoArchive(self.repository, self.registry, self.root, "America/Los_Angeles")

    def test_backfill_sorts_generation_times_and_separates_categories_and_local_days(self):
        self.asset("clip3", "compose", "2026-11-18T08:05:00Z", b"next day")
        self.asset("clip2", "compose", "2026-11-18T07:30:00Z", b"second")
        self.asset("final1", "final", "2026-11-18T07:40:00Z", b"final", suffix=".mov", status="approved")
        self.asset("clip1", "compose", "2026-11-18T07:15:00Z", b"first")
        self.asset("failed", "compose", "2026-11-18T07:10:00Z", b"failed", status="failed")

        self.assertEqual(self.archive().reconcile(), {"compose": 3, "final": 1})
        self.repository.read_assets.assert_called_once_with(scope="production", asset_types=("compose", "final"))
        expected = {"合成视频/2026-11-17/0001.mp4": b"first", "合成视频/2026-11-17/0002.mp4": b"second",
                    "合成视频/2026-11-18/0001.mp4": b"next day", "最终视频/2026-11-17/0001.mov": b"final"}
        self.assertEqual({str(path.relative_to(self.root)): path.read_bytes()
                          for path in self.root.rglob("*") if path.is_file()}, expected)

        self.registry.content.reset_mock()
        self.assertEqual(self.archive().reconcile(), {"compose": 3, "final": 1})
        self.registry.content.assert_not_called()
        self.asset("clip4", "compose", "2026-11-18T08:10:00Z", b"newly rendered")
        self.assertEqual(self.archive().reconcile(), {"compose": 4, "final": 1})
        self.assertEqual((self.root / "合成视频/2026-11-18/0002.mp4").read_bytes(), b"newly rendered")
        self.registry.content.assert_called_once_with("clip4")
        self.assertEqual(self.archive().archive_path_for(self.assets[-1]),
                         (self.root / "合成视频/2026-11-18/0002.mp4").resolve())

    def test_copy_failure_reserves_first_slot_and_does_not_replace_other_files(self):
        first = self.asset("first", "compose", "2026-11-18T12:00:00Z", b"first")
        self.asset("second", "compose", "2026-11-18T13:00:00Z", b"second")
        output = self.root / "合成视频/2026-11-18"
        output.mkdir(parents=True)
        (output / "0001.mp4").write_bytes(b"existing user's video")
        first.write_bytes(b"wrong")
        with self.assertLogs("app.integrations.asset_video_archive", level="WARNING"):
            self.assertEqual(self.archive().reconcile(), {"compose": 1, "final": 0})
        self.assertFalse((output / "0002.mp4").exists())
        self.assertEqual((output / "0003.mp4").read_bytes(), b"second")

        first.write_bytes(b"first")
        self.assertEqual(self.archive().reconcile(), {"compose": 2, "final": 0})
        self.assertEqual((output / "0002.mp4").read_bytes(), b"first")
        self.assertEqual((output / "0001.mp4").read_bytes(), b"existing user's video")
        self.assertEqual(first.read_bytes(), b"first")

    def test_archive_conflict_is_detected_even_after_previous_verification(self):
        self.asset("clip", "final", "2026-11-18T12:00:00Z", b"approved file")
        archive = self.archive()
        self.assertEqual(archive.reconcile()["final"], 1)
        target = self.root / "最终视频/2026-11-18/0001.mp4"
        target.write_bytes(b"modified file")
        with self.assertLogs("app.integrations.asset_video_archive", level="WARNING"):
            self.assertEqual(archive.reconcile()["final"], 0)
        self.assertEqual(target.read_bytes(), b"modified file")

    def test_deleted_or_moved_archive_file_is_not_recreated_and_slot_is_preserved(self):
        self.asset("clip1", "compose", "2026-11-18T12:00:00Z", b"first")
        self.asset("clip2", "compose", "2026-11-18T13:00:00Z", b"second")
        archive = self.archive()
        self.assertEqual(archive.reconcile(), {"compose": 2, "final": 0})
        first_archived = self.root / "合成视频/2026-11-18/0001.mp4"
        second_archived = self.root / "合成视频/2026-11-18/0002.mp4"
        self.assertTrue(first_archived.is_file())
        self.assertTrue(second_archived.is_file())

        # User cuts/moves or deletes 0001.mp4 out of ~/video/合成视频/
        first_archived.unlink()
        self.registry.content.reset_mock()

        # Reconcile (even on a fresh instance after restart) must NOT recreate 0001.mp4
        self.assertEqual(self.archive().reconcile(), {"compose": 1, "final": 0})
        self.assertFalse(first_archived.exists())
        self.assertTrue(second_archived.is_file())
        self.registry.content.assert_not_called()
        self.assertIsNone(self.archive().archive_path_for(self.assets[0]))
        self.assertFalse(first_archived.exists())

        # Newly created video must take 0003.mp4 (never reusing 0001.mp4)
        self.asset("clip3", "compose", "2026-11-18T14:00:00Z", b"third")
        self.assertEqual(self.archive().reconcile(), {"compose": 2, "final": 0})
        self.assertFalse(first_archived.exists())
        self.assertEqual((self.root / "合成视频/2026-11-18/0003.mp4").read_bytes(), b"third")
        self.registry.content.assert_called_once_with("clip3")
