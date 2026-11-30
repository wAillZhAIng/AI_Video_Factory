"""Explicit, one-shot recovery contracts for interrupted Jianying imports.

These tests intentionally exercise only the durable queue and request helper;
they never launch desktop automation or read/write the workbench runtime.
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

SERVER_ROOT = Path(__file__).resolve().parents[1] / "server"
sys.path.insert(0, str(SERVER_ROOT))
import main
from matting_queue import DIRECT_OPEN_DRAFT_RECEIPT_STRATEGY, MattingQueue


MEDIA_ID = "a" * 32
HANDOFF_ID = "b" * 64
SOURCE_SHA = "c" * 64
ENTRY_SHA = "d" * 64
ENTRY_ID = "e" * 32
JOB_ID = "f" * 32


def interrupted_entry(*, status="running", recovery_required=False, history=None):
    return {
        "id": ENTRY_ID,
        "identity": HANDOFF_ID,
        "handoff_id": HANDOFF_ID,
        "automatic_handoff": True,
        "media_id": MEDIA_ID,
        "source_sha256": SOURCE_SHA,
        "source_entry_sha256": ENTRY_SHA,
        "options": {"mode": "jianying-fine"},
        "status": status,
        "job_id": JOB_ID,
        "progress": 38,
        "attempt": 1,
        "created_at": 100.0,
        "message": "剪映导入中断",
        "recovery_required": recovery_required,
        **({"recovery_attempt_history": history} if history is not None else {}),
    }


def interrupted_job():
    return {
        "id": JOB_ID,
        "kind": "matting",
        "status": "running",
        "progress": 38,
        "message": "正在导入剪映",
        "media_id": MEDIA_ID,
        "handoff_id": HANDOFF_ID,
    }


class RecoveryResumeImportTests(unittest.TestCase):
    def write_queue(self, root: Path, entry: dict) -> Path:
        path = root / "matting-queue.json"
        path.write_text(json.dumps({"entries": [entry]}), encoding="utf-8")
        return path

    def make_queue(self, path: Path, jobs: dict, run_job=None) -> MattingQueue:
        return MattingQueue(
            path,
            run_job or (lambda *_args: None),
            jobs,
            threading.RLock(),
            recover=True,
        )

    def stop(self, queue: MattingQueue) -> None:
        queue.shutdown()
        if queue.worker:
            queue.worker.join(2)
        if queue.export_worker:
            queue.export_worker.join(2)

    @staticmethod
    def direct_open_failure(*, entry_id=ENTRY_ID, job_id=JOB_ID, created_at=100.0):
        entry = interrupted_entry(status="failed", recovery_required=False)
        entry.update(
            id=entry_id,
            job_id=job_id,
            progress=5,
            created_at=created_at,
            message=("JIAN_YING_TIMELINE_ACTION_FAILED: "
                     "JIAN_YING_MEDIA_BIN_SOURCE_AMBIGUOUS count=0"),
        )
        return entry

    def test_boot_converts_interrupted_running_entry_to_inert_recovery_blocked(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_queue(Path(directory), interrupted_entry())
            calls = []
            queue = self.make_queue(path, {JOB_ID: interrupted_job()}, lambda *args: calls.append(args))
            try:
                row = queue.get()[0]
                self.assertEqual(row["status"], "recovery_blocked")
                self.assertTrue(row["recovery_required"])
                queue.start()
                time.sleep(0.05)
                self.assertEqual(calls, [])
                self.assertEqual(queue.get()[0]["status"], "recovery_blocked")
            finally:
                self.stop(queue)

    def test_explicit_resume_assigns_fresh_job_and_preserves_bounded_attempt_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            old_history = [{"sequence": value} for value in range(8)]
            entry = interrupted_entry(status="recovery_blocked", recovery_required=True, history=old_history)
            path = self.write_queue(Path(directory), entry)
            jobs = {JOB_ID: interrupted_job()}
            queue = self.make_queue(path, jobs)
            try:
                with patch.object(queue, "start") as start:
                    resumed = queue.resume_import(ENTRY_ID, JOB_ID, automated_handoff=True)
                self.assertEqual(resumed["status"], "queued")
                self.assertNotEqual(resumed["job_id"], JOB_ID)
                self.assertTrue(resumed["recovery_resume_armed"])
                self.assertEqual(resumed["resume_import_count"], 1)
                self.assertEqual(resumed["progress"], 0)
                self.assertEqual(len(resumed["recovery_attempt_history"]), 4)
                snapshot = resumed["recovery_attempt_history"][-1]
                self.assertEqual(snapshot["entry"]["job_id"], JOB_ID)
                self.assertEqual(snapshot["entry"]["status"], "recovery_blocked")
                self.assertEqual(snapshot["job"]["status"], "running")
                self.assertIn(resumed["job_id"], jobs)
                start.assert_called_once_with()
            finally:
                self.stop(queue)

    def test_boot_does_not_replay_an_armed_explicit_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = self.write_queue(root, interrupted_entry(status="recovery_blocked", recovery_required=True))
            jobs = {JOB_ID: interrupted_job()}
            queue = self.make_queue(path, jobs)
            try:
                with patch.object(queue, "start"):
                    resumed = queue.resume_import(ENTRY_ID, JOB_ID, automated_handoff=True)
            finally:
                self.stop(queue)

            calls = []
            restarted = self.make_queue(path, {}, lambda *args: calls.append(args))
            try:
                row = restarted.get()[0]
                self.assertEqual(row["job_id"], resumed["job_id"])
                self.assertEqual(row["status"], "recovery_blocked")
                self.assertTrue(row["recovery_required"])
                self.assertFalse(row["recovery_resume_armed"])
                restarted.start()
                time.sleep(0.05)
                self.assertEqual(calls, [])
            finally:
                self.stop(restarted)

    def test_bad_status_ids_active_identity_and_second_resume_are_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            entry = interrupted_entry(status="recovery_blocked", recovery_required=True)
            path = self.write_queue(Path(directory), entry)
            queue = self.make_queue(path, {JOB_ID: interrupted_job()})
            try:
                with self.assertRaisesRegex(ValueError, "EXPLICIT_HANDOFF_REQUIRED"):
                    queue.resume_import("not-an-id", JOB_ID, automated_handoff=True)
                with self.assertRaisesRegex(ValueError, "EXPLICIT_HANDOFF_REQUIRED"):
                    queue.resume_import(ENTRY_ID, JOB_ID, automated_handoff=False)
                with self.assertRaisesRegex(ValueError, "ENTRY_NOT_RESUMABLE"):
                    queue.resume_import(ENTRY_ID, "0" * 32, automated_handoff=True)

                queue.entries[0]["status"] = "failed"
                with self.assertRaisesRegex(ValueError, "ENTRY_NOT_RESUMABLE"):
                    queue.resume_import(ENTRY_ID, JOB_ID, automated_handoff=True)
                queue.entries[0]["status"] = "recovery_blocked"

                active = dict(queue.entries[0])
                active.update(id="1" * 32, job_id="2" * 32, status="queued", recovery_required=False)
                queue.entries.append(active)
                with self.assertRaisesRegex(ValueError, "ACTIVE_IDENTITY_EXISTS"):
                    queue.resume_import(ENTRY_ID, JOB_ID, automated_handoff=True)
                queue.entries.pop()

                queue.entries[0]["resume_import_count"] = 1
                with self.assertRaisesRegex(ValueError, "RETRY_LIMIT_REACHED"):
                    queue.resume_import(ENTRY_ID, JOB_ID, automated_handoff=True)
            finally:
                self.stop(queue)

    def test_direct_open_draft_receipt_repair_is_one_shot_and_preserves_c3_like_history(self):
        """A consumed restart recovery may not hide the new evidence strategy."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            exhausted_id, exhausted_job_id = "1" * 32, "2" * 32
            canonical = self.direct_open_failure()
            exhausted = interrupted_entry(status="recovery_blocked", recovery_required=True)
            exhausted.update(
                id=exhausted_id,
                job_id=exhausted_job_id,
                progress=5,
                created_at=200.0,
                resume_import_count=1,
                message="显式恢复后应用重启；不会再次自动导入",
            )
            path = root / "matting-queue.json"
            path.write_text(json.dumps({"entries": [canonical, exhausted]}), encoding="utf-8")
            jobs = {
                JOB_ID: {**interrupted_job(), "status": "error", "progress": 5},
                exhausted_job_id: {**interrupted_job(), "id": exhausted_job_id, "status": "error", "progress": 5},
            }
            queue = self.make_queue(path, jobs)
            try:
                before_binding = {
                    key: queue.entries[0][key]
                    for key in ("id", "identity", "handoff_id", "media_id", "source_sha256", "source_entry_sha256", "options", "created_at")
                }
                with patch.object(queue, "start") as start:
                    repaired = queue.retry_import_via_direct_open_draft_receipt(
                        ENTRY_ID,
                        JOB_ID,
                        automated_handoff=True,
                        strategy_revision=DIRECT_OPEN_DRAFT_RECEIPT_STRATEGY,
                    )
                self.assertEqual(repaired["id"], ENTRY_ID)
                self.assertEqual(repaired["status"], "queued")
                self.assertNotEqual(repaired["job_id"], JOB_ID)
                self.assertTrue(repaired["direct_open_draft_receipt_repair_armed"])
                self.assertEqual(repaired["direct_open_draft_receipt_repair_count"], 1)
                self.assertEqual(repaired["import_strategy_revision"], DIRECT_OPEN_DRAFT_RECEIPT_STRATEGY)
                self.assertEqual(repaired["resume_import_count"], 1)
                self.assertEqual(repaired["recovery_attempt_history"][-1]["reason"],
                                 "operator_explicit_direct_open_draft_receipt_repair")
                self.assertEqual(repaired["recovery_attempt_history"][-1]["strategy_revision"],
                                 DIRECT_OPEN_DRAFT_RECEIPT_STRATEGY)
                self.assertEqual(repaired["recovery_attempt_history"][-1]["entry"]["job_id"], JOB_ID)
                self.assertEqual(
                    {key: repaired[key] for key in before_binding},
                    before_binding,
                )
                self.assertIn(repaired["job_id"], jobs)
                start.assert_called_once_with()
                with self.assertRaisesRegex(ValueError, "NOT_ELIGIBLE"):
                    queue.retry_import_via_direct_open_draft_receipt(
                        ENTRY_ID,
                        repaired["job_id"],
                        automated_handoff=True,
                        strategy_revision=DIRECT_OPEN_DRAFT_RECEIPT_STRATEGY,
                    )
            finally:
                self.stop(queue)

            calls = []
            restarted = self.make_queue(path, {}, lambda *args: calls.append(args))
            try:
                row = restarted.get()[0]
                self.assertEqual(row["status"], "recovery_blocked")
                self.assertTrue(row["recovery_required"])
                self.assertFalse(row["direct_open_draft_receipt_repair_armed"])
                self.assertEqual(row["direct_open_draft_receipt_repair_count"], 1)
                restarted.start()
                time.sleep(0.05)
                self.assertEqual(calls, [])
            finally:
                self.stop(restarted)

    def test_direct_open_draft_receipt_repair_rejects_active_or_result_peers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            active_id, active_job_id = "1" * 32, "2" * 32
            canonical = self.direct_open_failure()
            active = interrupted_entry(status="queued", recovery_required=False)
            active.update(id=active_id, job_id=active_job_id, progress=0, created_at=200.0)
            path = root / "matting-queue.json"
            path.write_text(json.dumps({"entries": [canonical, active]}), encoding="utf-8")
            jobs = {
                JOB_ID: {**interrupted_job(), "status": "error", "progress": 5},
                active_job_id: {**interrupted_job(), "id": active_job_id, "status": "queued", "progress": 0},
            }
            queue = self.make_queue(path, jobs)
            try:
                with self.assertRaisesRegex(ValueError, "ACTIVE_IDENTITY_EXISTS"):
                    queue.retry_import_via_direct_open_draft_receipt(
                        ENTRY_ID, JOB_ID, automated_handoff=True,
                        strategy_revision=DIRECT_OPEN_DRAFT_RECEIPT_STRATEGY,
                    )
            finally:
                self.stop(queue)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            running_id, running_job_id = "5" * 32, "6" * 32
            canonical = self.direct_open_failure()
            stale = interrupted_entry(status="failed", recovery_required=False)
            stale.update(
                id=running_id,
                job_id=running_job_id,
                progress=5,
                created_at=200.0,
                message="JIAN_YING_NAMED_AX_PRESS_FAILED: stale queue row",
            )
            path = root / "matting-queue.json"
            path.write_text(json.dumps({"entries": [canonical, stale]}), encoding="utf-8")
            jobs = {
                JOB_ID: {**interrupted_job(), "status": "error", "progress": 5},
                running_job_id: {**interrupted_job(), "id": running_job_id, "status": "running", "progress": 5},
            }
            queue = self.make_queue(path, jobs)
            try:
                with self.assertRaisesRegex(ValueError, "ACTIVE_IDENTITY_EXISTS"):
                    queue.retry_import_via_direct_open_draft_receipt(
                        ENTRY_ID, JOB_ID, automated_handoff=True,
                        strategy_revision=DIRECT_OPEN_DRAFT_RECEIPT_STRATEGY,
                    )
            finally:
                self.stop(queue)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result_id, result_job_id = "3" * 32, "4" * 32
            canonical = self.direct_open_failure()
            result = interrupted_entry(status="failed", recovery_required=False)
            result.update(
                id=result_id,
                job_id=result_job_id,
                progress=5,
                created_at=200.0,
                review={"handoff_status": "EXPORT_PENDING"},
            )
            path = root / "matting-queue.json"
            path.write_text(json.dumps({"entries": [canonical, result]}), encoding="utf-8")
            jobs = {
                JOB_ID: {**interrupted_job(), "status": "error", "progress": 5},
                result_job_id: {**interrupted_job(), "id": result_job_id, "status": "error", "progress": 5},
            }
            queue = self.make_queue(path, jobs)
            try:
                with self.assertRaisesRegex(ValueError, "RESULT_EVIDENCE_EXISTS"):
                    queue.retry_import_via_direct_open_draft_receipt(
                        ENTRY_ID, JOB_ID, automated_handoff=True,
                        strategy_revision=DIRECT_OPEN_DRAFT_RECEIPT_STRATEGY,
                    )
            finally:
                self.stop(queue)

    def test_direct_open_repair_is_preferred_to_an_older_plain_failed_history(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            older_id, older_job_id = "1" * 32, "2" * 32
            older = interrupted_entry(status="failed", recovery_required=False)
            older.update(
                id=older_id,
                job_id=older_job_id,
                progress=5,
                created_at=10.0,
                message="JIAN_YING_NAMED_AX_PRESS_FAILED: import control missing",
            )
            repairable = self.direct_open_failure(created_at=20.0)
            path = root / "matting-queue.json"
            path.write_text(json.dumps({"entries": [older, repairable]}), encoding="utf-8")
            jobs = {
                older_job_id: {**interrupted_job(), "id": older_job_id, "status": "error", "progress": 5},
                JOB_ID: {**interrupted_job(), "status": "error", "progress": 5},
            }
            queue = self.make_queue(path, jobs)
            try:
                repeated, created = queue.enqueue(
                    MEDIA_ID,
                    {"mode": "jianying-fine"},
                    handoff_id=HANDOFF_ID,
                    source_sha256=SOURCE_SHA,
                    source_entry_sha256=ENTRY_SHA,
                )
                self.assertFalse(created)
                self.assertEqual(repeated["id"], ENTRY_ID)
            finally:
                self.stop(queue)

    def test_failed_identity_is_canonical_and_cannot_create_a_second_jianying_import(self):
        """A retrying submit must expose the original failure, not clone it."""
        with tempfile.TemporaryDirectory() as directory:
            entry = interrupted_entry(status="failed", recovery_required=False)
            entry.update(
                progress=5,
                created_at=100.0,
                message="JIAN_YING_MEDIA_BIN_SOURCE_AMBIGUOUS count=0",
            )
            path = self.write_queue(Path(directory), entry)
            jobs = {JOB_ID: {**interrupted_job(), "status": "error", "progress": 5}}
            queue = self.make_queue(path, jobs)
            try:
                repeated, created = queue.enqueue(
                    MEDIA_ID,
                    {"mode": "jianying-fine"},
                    handoff_id=HANDOFF_ID,
                    source_sha256=SOURCE_SHA,
                    source_entry_sha256=ENTRY_SHA,
                )
                self.assertFalse(created)
                self.assertEqual(repeated["id"], ENTRY_ID)
                self.assertEqual(repeated["job_id"], JOB_ID)
                self.assertEqual(repeated["status"], "failed")
                self.assertEqual(len(queue.get()), 1)
                self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["entries"], [entry])
            finally:
                self.stop(queue)

    def test_eligible_named_panel_repair_beats_an_older_ordinary_failed_duplicate(self):
        """Old duplicate history cannot hide the one bounded repair path."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            older_id, older_job_id = "1" * 32, "2" * 32
            older = interrupted_entry(status="failed", recovery_required=False)
            older.update(
                id=older_id,
                job_id=older_job_id,
                created_at=10.0,
                progress=5,
                message="JIAN_YING_NAMED_AX_PRESS_FAILED: import button unavailable",
            )
            repairable = interrupted_entry(status="failed", recovery_required=False)
            repairable.update(
                created_at=20.0,
                progress=5,
                resume_import_count=1,
                import_panel_repair_count=0,
                message="JIAN_YING_TIMELINE_ACTION_FAILED: "
                        "JIAN_YING_MEDIA_BIN_SOURCE_AMBIGUOUS count=0",
            )
            path = root / "matting-queue.json"
            path.write_text(json.dumps({"entries": [older, repairable]}), encoding="utf-8")
            jobs = {
                older_job_id: {**interrupted_job(), "id": older_job_id, "status": "error", "progress": 5},
                JOB_ID: {**interrupted_job(), "status": "error", "progress": 5},
            }
            queue = self.make_queue(path, jobs)
            try:
                repeated, created = queue.enqueue(
                    MEDIA_ID,
                    {"mode": "jianying-fine"},
                    handoff_id=HANDOFF_ID,
                    source_sha256=SOURCE_SHA,
                    source_entry_sha256=ENTRY_SHA,
                )
                self.assertFalse(created)
                self.assertEqual(repeated["id"], ENTRY_ID)
                self.assertEqual(repeated["job_id"], JOB_ID)
                self.assertEqual(repeated["resume_import_count"], 1)
                self.assertEqual(len(queue.get()), 2)
            finally:
                self.stop(queue)

    def test_exhausted_recovery_blocked_row_does_not_hide_named_panel_repair(self):
        """A consumed resume is history, unlike a still-resumable interruption."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            exhausted_id, exhausted_job_id = "1" * 32, "2" * 32
            exhausted = interrupted_entry(status="recovery_blocked", recovery_required=True)
            exhausted.update(
                id=exhausted_id,
                job_id=exhausted_job_id,
                created_at=10.0,
                progress=5,
                resume_import_count=1,
                message="显式恢复后应用重启；不会再次自动导入",
            )
            repairable = interrupted_entry(status="failed", recovery_required=False)
            repairable.update(
                created_at=20.0,
                progress=5,
                resume_import_count=1,
                import_panel_repair_count=0,
                message="JIAN_YING_TIMELINE_ACTION_FAILED: "
                        "JIAN_YING_MEDIA_BIN_SOURCE_AMBIGUOUS count=0",
            )
            path = root / "matting-queue.json"
            path.write_text(json.dumps({"entries": [exhausted, repairable]}), encoding="utf-8")
            jobs = {
                exhausted_job_id: {**interrupted_job(), "id": exhausted_job_id, "status": "error", "progress": 5},
                JOB_ID: {**interrupted_job(), "status": "error", "progress": 5},
            }
            queue = self.make_queue(path, jobs)
            try:
                repeated, created = queue.enqueue(
                    MEDIA_ID,
                    {"mode": "jianying-fine"},
                    handoff_id=HANDOFF_ID,
                    source_sha256=SOURCE_SHA,
                    source_entry_sha256=ENTRY_SHA,
                )
                self.assertFalse(created)
                self.assertEqual(repeated["id"], ENTRY_ID)
                self.assertEqual(repeated["job_id"], JOB_ID)
            finally:
                self.stop(queue)

    def test_archive_duplicate_import_failures_preserves_snapshot_and_cleanup_ids(self):
        """Archiving writes evidence first; a later maintainer may reclaim files."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            duplicate_id, duplicate_job_id = "1" * 32, "2" * 32
            blocked_id, blocked_job_id = "3" * 32, "4" * 32
            canonical = interrupted_entry(status="failed", recovery_required=False)
            canonical.update(
                created_at=30.0,
                progress=5,
                resume_import_count=1,
                import_panel_repair_count=0,
                message="JIAN_YING_TIMELINE_ACTION_FAILED: "
                        "JIAN_YING_MEDIA_BIN_SOURCE_AMBIGUOUS count=0",
            )
            duplicate = interrupted_entry(status="failed", recovery_required=False)
            duplicate.update(
                id=duplicate_id,
                job_id=duplicate_job_id,
                created_at=10.0,
                progress=5,
                message="JIAN_YING_NAMED_AX_PRESS_FAILED: no button",
            )
            exhausted = interrupted_entry(status="recovery_blocked", recovery_required=True)
            exhausted.update(
                id=blocked_id,
                job_id=blocked_job_id,
                created_at=20.0,
                progress=5,
                resume_import_count=1,
                message="显式恢复后应用重启；不会再次自动导入",
            )
            path = root / "matting-queue.json"
            path.write_text(json.dumps({"entries": [canonical, duplicate, exhausted]}), encoding="utf-8")
            jobs = {
                JOB_ID: {**interrupted_job(), "status": "error", "progress": 5},
                duplicate_job_id: {**interrupted_job(), "id": duplicate_job_id, "status": "error", "progress": 5},
                blocked_job_id: {**interrupted_job(), "id": blocked_job_id, "status": "error", "progress": 5},
            }
            queue = self.make_queue(path, jobs)
            try:
                result = queue.archive_duplicate_failures(HANDOFF_ID, canonical_entry_id=ENTRY_ID)
                self.assertEqual(result["canonical_entry_id"], ENTRY_ID)
                self.assertEqual(result["archived_entry_ids"], [duplicate_id, blocked_id])
                self.assertEqual(result["archive_safe_job_ids"], [duplicate_job_id, blocked_job_id])
                rows = {row["id"]: row for row in queue.get()}
                self.assertEqual(rows[ENTRY_ID]["status"], "failed")
                for entry_id, job_id in ((duplicate_id, duplicate_job_id), (blocked_id, blocked_job_id)):
                    archived = rows[entry_id]
                    self.assertEqual(archived["status"], "archived_duplicate")
                    self.assertEqual(archived["archive"]["canonical_entry_id"], ENTRY_ID)
                    self.assertEqual(archived["archive"]["archive_safe_job_id"], job_id)
                    self.assertEqual(archived["archive"]["original_entry"]["job_id"], job_id)
                saved = json.loads(path.read_text(encoding="utf-8"))["entries"]
                self.assertEqual({row["id"]: row["status"] for row in saved}[duplicate_id], "archived_duplicate")
            finally:
                self.stop(queue)

            restarted = self.make_queue(path, jobs)
            try:
                rows = {row["id"]: row for row in restarted.get()}
                self.assertEqual(rows[duplicate_id]["status"], "archived_duplicate")
                self.assertEqual(rows[blocked_id]["status"], "archived_duplicate")
            finally:
                self.stop(restarted)

    def test_archive_never_reclassifies_live_or_result_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            quality_id, quality_job_id = "1" * 32, "2" * 32
            failed_id, failed_job_id = "3" * 32, "4" * 32
            active = interrupted_entry(status="queued", recovery_required=False)
            active.update(progress=0, created_at=10.0)
            quality = interrupted_entry(status="quality_failed", recovery_required=False)
            quality.update(id=quality_id, job_id=quality_job_id, progress=100, created_at=20.0,
                           quality_gate={"passed": False}, result_sha256="a" * 64)
            failed = interrupted_entry(status="failed", recovery_required=False)
            failed.update(id=failed_id, job_id=failed_job_id, progress=5, created_at=30.0,
                          message="JIAN_YING_NAMED_AX_PRESS_FAILED: no button")
            path = root / "matting-queue.json"
            path.write_text(json.dumps({"entries": [active, quality, failed]}), encoding="utf-8")
            jobs = {
                JOB_ID: {**interrupted_job(), "status": "queued", "progress": 0},
                quality_job_id: {**interrupted_job(), "id": quality_job_id, "status": "done", "result_sha256": "a" * 64},
                failed_job_id: {**interrupted_job(), "id": failed_job_id, "status": "error", "progress": 5},
            }
            queue = self.make_queue(path, jobs)
            try:
                result = queue.archive_duplicate_failures(HANDOFF_ID, canonical_entry_id=ENTRY_ID)
                self.assertEqual(result["archived_entry_ids"], [failed_id])
                rows = {row["id"]: row for row in queue.get()}
                self.assertEqual(rows[ENTRY_ID]["status"], "queued")
                self.assertEqual(rows[quality_id]["status"], "quality_failed")
                self.assertEqual(rows[failed_id]["status"], "archived_duplicate")
            finally:
                self.stop(queue)

    def test_archive_rolls_back_in_memory_when_atomic_save_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            duplicate_id, duplicate_job_id = "1" * 32, "2" * 32
            canonical = interrupted_entry(status="failed", recovery_required=False)
            canonical.update(
                progress=5,
                resume_import_count=1,
                import_panel_repair_count=0,
                message="JIAN_YING_TIMELINE_ACTION_FAILED: "
                        "JIAN_YING_MEDIA_BIN_SOURCE_AMBIGUOUS count=0",
            )
            duplicate = interrupted_entry(status="failed", recovery_required=False)
            duplicate.update(id=duplicate_id, job_id=duplicate_job_id, created_at=10.0, progress=5,
                             message="JIAN_YING_NAMED_AX_PRESS_FAILED: no button")
            path = root / "matting-queue.json"
            path.write_text(json.dumps({"entries": [canonical, duplicate]}), encoding="utf-8")
            jobs = {
                JOB_ID: {**interrupted_job(), "status": "error", "progress": 5},
                duplicate_job_id: {**interrupted_job(), "id": duplicate_job_id, "status": "error", "progress": 5},
            }
            queue = self.make_queue(path, jobs)
            try:
                before = json.loads(json.dumps(queue.entries))
                with patch.object(queue, "_save", side_effect=OSError("disk full")):
                    with self.assertRaisesRegex(OSError, "disk full"):
                        queue.archive_duplicate_failures(HANDOFF_ID, canonical_entry_id=ENTRY_ID)
                self.assertEqual(queue.entries, before)
            finally:
                self.stop(queue)

    def test_same_handoff_with_different_source_binding_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            entry = interrupted_entry(status="failed", recovery_required=False)
            path = self.write_queue(Path(directory), entry)
            queue = self.make_queue(path, {JOB_ID: {**interrupted_job(), "status": "error"}})
            try:
                with self.assertRaisesRegex(ValueError, "IDENTITY_BINDING_CONFLICT"):
                    queue.enqueue(
                        MEDIA_ID,
                        {"mode": "jianying-fine"},
                        handoff_id=HANDOFF_ID,
                        source_sha256="1" * 64,
                        source_entry_sha256=ENTRY_SHA,
                    )
                self.assertEqual(len(queue.get()), 1)
            finally:
                self.stop(queue)

    def test_http_helper_requires_attestation_and_returns_new_queue_binding(self):
        response_entry = {
            "id": ENTRY_ID,
            "job_id": "3" * 32,
            "handoff_id": HANDOFF_ID,
            "status": "queued",
        }
        queue = Mock(resume_import=Mock(return_value=response_entry))
        with patch.object(main, "matting_queue", queue):
            response = main._resume_automatic_import(ENTRY_ID, {
                "job_id": JOB_ID,
                "automated_handoff": True,
            })
            with self.assertRaisesRegex(main.RequestError, "AUTOMATIC_HANDOFF_REQUIRED"):
                main._resume_automatic_import(ENTRY_ID, {"job_id": JOB_ID})
        queue.resume_import.assert_called_once_with(ENTRY_ID, JOB_ID, automated_handoff=True)
        self.assertEqual(response["queue_entry_id"], ENTRY_ID)
        self.assertEqual(response["job_id"], "3" * 32)
        self.assertFalse(response["created"])

    def test_direct_open_draft_receipt_v3_http_helper_requires_exact_request(self):
        response_entry = {
            "id": ENTRY_ID,
            "job_id": "4" * 32,
            "handoff_id": HANDOFF_ID,
            "status": "queued",
        }
        queue = Mock(retry_import_via_direct_open_draft_receipt_v3=Mock(return_value=response_entry))
        body = {
            "job_id": JOB_ID,
            "automated_handoff": True,
            "import_strategy_revision": "direct-open-draft-receipt-v3",
        }
        with patch.object(main, "matting_queue", queue):
            for invalid, error in (
                ({"automated_handoff": False}, "AUTOMATIC_HANDOFF_REQUIRED"),
                ({"import_strategy_revision": DIRECT_OPEN_DRAFT_RECEIPT_STRATEGY}, "STRATEGY_REVISION_REQUIRED"),
                ({"job_id": "incorrect"}, "DIRECT_OPEN_DRAFT_RECEIPT_JOB_REQUIRED"),
                ({"options": {}}, "DIRECT_OPEN_DRAFT_RECEIPT_INVALID_REQUEST"),
            ):
                with self.subTest(error=error), self.assertRaisesRegex(main.RequestError, error):
                    main._repair_import_via_direct_open_draft_receipt_v3(ENTRY_ID, {**body, **invalid})
            response = main._repair_import_via_direct_open_draft_receipt_v3(ENTRY_ID, body)
        queue.retry_import_via_direct_open_draft_receipt_v3.assert_called_once_with(
            ENTRY_ID, JOB_ID, automated_handoff=True, strategy_revision="direct-open-draft-receipt-v3",
        )
        self.assertEqual(response["queue_entry_id"], ENTRY_ID)
        self.assertEqual(response["job_id"], "4" * 32)

    def test_http_dispatch_offers_v3_but_does_not_expose_the_import_panel(self):
        handler = object.__new__(main.Handler)
        handler._same_origin = Mock()
        handler._read_json = Mock(return_value={})
        handler.send_json = Mock()
        base = f"/api/matting-queue/{ENTRY_ID}"
        with patch.object(main, "_repair_import_via_direct_open_draft_receipt_v3") as repair:
            handler.path = f"{base}/retry-import-via-panel"
            handler.do_POST()
            self.assertEqual(handler.send_json.call_args.args[1], 404)
            repair.assert_not_called()

            handler.path = f"{base}/retry-direct-open-draft-receipt-v3"
            handler.do_POST()
            repair.assert_called_once_with(ENTRY_ID, {})
            handler.send_json.assert_called_with(repair.return_value, 202)

    def test_direct_open_draft_receipt_http_helper_requires_exact_revision(self):
        response_entry = {
            "id": ENTRY_ID,
            "job_id": "5" * 32,
            "handoff_id": HANDOFF_ID,
            "status": "queued",
        }
        queue = Mock(retry_import_via_direct_open_draft_receipt=Mock(return_value=response_entry))
        body = {
            "job_id": JOB_ID,
            "automated_handoff": True,
            "import_strategy_revision": DIRECT_OPEN_DRAFT_RECEIPT_STRATEGY,
        }
        with patch.object(main, "matting_queue", queue):
            response = main._repair_import_via_direct_open_draft_receipt(ENTRY_ID, body)
            with self.assertRaisesRegex(main.RequestError, "AUTOMATIC_HANDOFF_REQUIRED"):
                main._repair_import_via_direct_open_draft_receipt(ENTRY_ID, {
                    "job_id": JOB_ID,
                    "import_strategy_revision": DIRECT_OPEN_DRAFT_RECEIPT_STRATEGY,
                })
            with self.assertRaisesRegex(main.RequestError, "STRATEGY_REVISION_REQUIRED"):
                main._repair_import_via_direct_open_draft_receipt(ENTRY_ID, {
                    "job_id": JOB_ID,
                    "automated_handoff": True,
                    "import_strategy_revision": "another-strategy",
                })
        queue.retry_import_via_direct_open_draft_receipt.assert_called_once_with(
            ENTRY_ID,
            JOB_ID,
            automated_handoff=True,
            strategy_revision=DIRECT_OPEN_DRAFT_RECEIPT_STRATEGY,
        )
        self.assertEqual(response["queue_entry_id"], ENTRY_ID)
        self.assertEqual(response["job_id"], "5" * 32)

    def test_duplicate_archive_http_helper_requires_attestation_and_exact_canonical_entry(self):
        response = {
            "handoff_id": HANDOFF_ID,
            "canonical_entry_id": ENTRY_ID,
            "archived_entry_ids": ["1" * 32],
            "archive_safe_job_ids": ["2" * 32],
        }
        queue = Mock(archive_duplicate_failures=Mock(return_value=response))
        with patch.object(main, "matting_queue", queue):
            for body in ({}, {"automated_handoff": True}, {"archive_duplicate_failures": True}):
                with self.assertRaisesRegex(main.RequestError, "ARCHIVE_ATTESTATION"):
                    main._archive_automatic_duplicate_failures(HANDOFF_ID, body)
            result = main._archive_automatic_duplicate_failures(HANDOFF_ID, {
                "automated_handoff": True,
                "archive_duplicate_failures": True,
                "canonical_entry_id": ENTRY_ID,
            })
        self.assertEqual(result["canonical_entry_id"], ENTRY_ID)
        queue.archive_duplicate_failures.assert_called_once_with(HANDOFF_ID, canonical_entry_id=ENTRY_ID)

    def test_embedded_ui_only_posts_explicit_recovery_for_recovery_blocked_rows(self):
        script = (Path(__file__).resolve().parents[1] / "web" / "cutout.js").read_text(encoding="utf-8")
        self.assertIn("resume-import", script)
        self.assertIn("automated_handoff: true", script)
        self.assertIn("entry.status === 'recovery_blocked'", script)
        self.assertIn("entry.recovery_required === true", script)
        self.assertIn("retry-direct-open-draft-receipt-v3", script)
        self.assertIn("direct-open-draft-receipt-v3", script)
        self.assertNotIn("retry-import-via-panel", script)


if __name__ == "__main__":
    unittest.main()
