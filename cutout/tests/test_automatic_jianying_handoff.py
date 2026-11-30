"""Automatic Jianying alpha-gate handoff contracts; no desktop app is invoked."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SERVER_ROOT = Path(__file__).resolve().parents[1] / "server"
sys.path.insert(0, str(SERVER_ROOT))
FACTORY_BACKEND = Path(__file__).resolve().parents[2] / "factory" / "backend"
sys.path.insert(0, str(FACTORY_BACKEND))

import handoff
from app.integrations.videofusion_contract import automatic_packet_review_valid
from handoff import HandoffStore, INBOX_SCHEMA, sha256
from matting_queue import MattingQueue


MEDIA_ID = "a" * 32
HANDOFF_ID = "b" * 64
SOURCE_SHA = "c" * 64
ENTRY_SHA = "d" * 64
RESULT_SHA = "e" * 64
PASSING_GATE = {
    "status": "passed", "passed": True, "frames": 24,
    "transparent_frames": 0, "opaque_frames": 0,
    "mean_foreground_coverage": 0.42,
}


class AutomaticQueueTests(unittest.TestCase):
    def wait_for(self, queue, predicate, timeout=2):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            rows = queue.get()
            if predicate(rows):
                return rows
            time.sleep(0.01)
        self.fail(f"queue did not reach expected state: {queue.get()}")

    def make_job(self, jobs, jobs_lock, *, gate=PASSING_GATE):
        def run_job(job_id, media_id, _options):
            with jobs_lock:
                jobs[job_id].update(
                    id=job_id, status="done", progress=100, media_id=media_id,
                    media_sha256=SOURCE_SHA, result_sha256=RESULT_SHA,
                    result_path="/isolated/result.mov", quality_gate=dict(gate),
                )
        return run_job

    def test_passing_alpha_gate_automatically_exports_a_bound_non_human_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            jobs, jobs_lock = {}, threading.RLock()
            exports = []

            def run_export(review, job):
                exports.append((dict(review), dict(job)))
                self.assertEqual(review["human_review"], "NOT_REQUIRED")
                self.assertEqual(review["alpha_quality"]["passed"], True)
                # The packet writer must replace the queue's pre-export
                # checkpoint with the final immutable Factory receipt.
                return {
                    "packet_path": str(Path(directory) / "packet.json"),
                    "review": {
                        **review,
                        "alpha_quality": {
                            **review["alpha_quality"],
                            "person_rgb_sha256": "1" * 64,
                            "person_alpha_sha256": "2" * 64,
                        },
                        "status": "READY",
                        "handoff_status": "EXPORTED",
                        "approval_version_id": "f" * 64,
                    },
                }

            queue = MattingQueue(Path(directory) / "queue.json", self.make_job(jobs, jobs_lock), jobs,
                                 jobs_lock, run_export=run_export)
            try:
                entry, created = queue.enqueue(
                    MEDIA_ID, {"mode": "jianying-fine"}, handoff_id=HANDOFF_ID,
                    source_sha256=SOURCE_SHA, source_entry_sha256=ENTRY_SHA,
                )
                self.assertTrue(created)
                rows = self.wait_for(queue, lambda rows: len(rows) == 1 and rows[0]["status"] == "handed_off")
                row = rows[0]
                self.assertEqual(len(exports), 1)
                self.assertEqual(row["id"], entry["id"])
                self.assertEqual(row["review"]["schema"], "videofusion.person-automatic-review.v1")
                self.assertEqual(row["review"]["source_entry_sha256"], ENTRY_SHA)
                self.assertEqual(row["review"]["alpha_quality"]["result_sha256"], RESULT_SHA)
                self.assertEqual(row["review"]["status"], "READY")
                self.assertEqual(row["review"]["handoff_status"], "EXPORTED")
            finally:
                queue.shutdown()
                if queue.worker:
                    queue.worker.join(2)
                if queue.export_worker:
                    queue.export_worker.join(2)

    def test_failed_alpha_gate_never_invokes_the_exporter(self):
        blocked_gate = {**PASSING_GATE, "status": "blocked", "passed": False,
                        "transparent_frames": PASSING_GATE["frames"]}
        with tempfile.TemporaryDirectory() as directory:
            jobs, jobs_lock = {}, threading.RLock()
            exports = []
            queue = MattingQueue(
                Path(directory) / "queue.json", self.make_job(jobs, jobs_lock, gate=blocked_gate), jobs,
                jobs_lock, run_export=lambda *_args: exports.append(True),
            )
            try:
                queue.enqueue(MEDIA_ID, {"mode": "jianying-fine"}, handoff_id=HANDOFF_ID,
                              source_sha256=SOURCE_SHA, source_entry_sha256=ENTRY_SHA)
                rows = self.wait_for(queue, lambda rows: len(rows) == 1 and rows[0]["status"] == "quality_failed")
                self.assertEqual(exports, [])
                self.assertNotIn("review", rows[0])
            finally:
                queue.shutdown()
                if queue.worker:
                    queue.worker.join(2)
                if queue.export_worker:
                    queue.export_worker.join(2)


class AutomaticPacketTests(unittest.TestCase):
    def test_handoff_packet_is_bound_to_exact_manifest_entry_and_alpha_gate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            downloads = root / "downloads"
            downloads.mkdir()
            source = downloads / "original.mp4"
            reference = root / "product.png"
            result = root / "person.mov"
            source.write_bytes(b"source-video")
            reference.write_bytes(b"product-reference")
            result.write_bytes(b"alpha-video")
            source_hash = sha256(source)
            handoff_id = hashlib.sha256(("||" + source_hash).encode()).hexdigest()
            manifest_row = {
                "handoff_id": handoff_id, "source_video": str(source), "source_sha256": source_hash,
                "reference_images": [{"path": str(reference), "sha256": sha256(reference)}],
                "screening": {"decision": "accepted"},
                "authorization": {"source_type": "creator_original", "authorization_reference": "owner-test",
                                  "watermark_attestation": "creator_original_clean"},
            }
            inbox = root / "inbox.json"
            inbox.write_text(json.dumps({"schema": INBOX_SCHEMA, "downloads_dir": str(downloads),
                                         "entries": [manifest_row]}), encoding="utf-8")
            store = HandoffStore(inbox, root / "approved", downloads)
            with patch.dict(os.environ, {"VIDEOFUSION_OPERATOR_SOURCES": str(root / "operator_sources.json")}):
                entry = store.entry_for(handoff_id)
            expected_entry_sha = hashlib.sha256(json.dumps(
                manifest_row, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")).hexdigest()
            self.assertEqual(entry["source_entry_sha256"], expected_entry_sha)
            job = {"id": "f" * 32, "status": "done", "media_sha256": source_hash,
                   "result_path": str(result), "result_sha256": sha256(result),
                   "quality_gate": {**PASSING_GATE}}
            review = {
                "schema": "videofusion.person-automatic-review.v1", "human_review": "NOT_REQUIRED",
                "decision_type": "AUTOMATIC_EXPORT_POLICY", "policy_id": "jianying-fine-export-v1",
                "handoff_status": "EXPORT_PENDING", "handoff_id": handoff_id,
                "source_handoff_id": handoff_id, "source_sha256": source_hash,
                "source_entry_sha256": expected_entry_sha, "result_sha256": sha256(result),
                "person_rgba_sha256": sha256(result), "video_fusion_job_id": job["id"],
                "alpha_quality": {**PASSING_GATE, "schema": "videofusion.alpha-quality-gate.v1",
                                  "source_sha256": source_hash, "result_sha256": sha256(result),
                                  "person_rgba_sha256": sha256(result)},
            }

            def fake_ffmpeg(args, **_kwargs):
                if Path(args[0]).name == "ffprobe":
                    return subprocess.CompletedProcess(args, 0,
                        json.dumps({"streams": [{"time_base": "1/1000"}]}).encode(), b"")
                Path(args[-1]).write_bytes(b"generated-" + Path(args[-1]).name.encode())
                return subprocess.CompletedProcess(args, 0, b"", b"")

            with patch.object(handoff, "_has_alpha_channel", return_value=True), \
                 patch.object(handoff.subprocess, "run", side_effect=fake_ffmpeg):
                receipt = store.export_approved(entry=entry, job=job, review=review)

            packet = json.loads(Path(receipt["packet_path"]).read_text(encoding="utf-8"))
            self.assertEqual(packet["schema"], "videofusion.person-automatic.v1")
            self.assertEqual(packet["human_review"], "NOT_REQUIRED")
            self.assertEqual(packet["source_entry_sha256"], expected_entry_sha)
            self.assertEqual(packet["alpha_quality"], packet["video_fusion_review"]["alpha_quality"])
            self.assertEqual(packet["alpha_quality"]["person_rgb_sha256"], packet["person_rgb_sha256"])
            self.assertEqual(packet["alpha_quality"]["person_alpha_sha256"], packet["person_alpha_sha256"])
            self.assertEqual(packet["video_fusion_review"]["status"], "READY")
            self.assertEqual(packet["video_fusion_review"]["handoff_status"], "EXPORTED")
            self.assertEqual(packet["video_fusion_review"]["approval_version_id"], packet["approval_version_id"])
            self.assertTrue(automatic_packet_review_valid(packet))

            # A recovery retry must validate and return the immutable final
            # receipt; it must not regress the nested status to EXPORT_PENDING.
            with patch.object(handoff, "_has_alpha_channel", return_value=True), \
                 patch.object(handoff.subprocess, "run", side_effect=AssertionError("must reuse packet")):
                repeated = store.export_approved(entry=entry, job=job, review=review)
            self.assertEqual(repeated["approval_version_id"], packet["approval_version_id"])
            self.assertEqual(repeated["video_fusion_review"]["status"], "READY")
            self.assertEqual(repeated["video_fusion_review"]["handoff_status"], "EXPORTED")
            self.assertEqual(repeated["video_fusion_review"]["approval_version_id"], packet["approval_version_id"])


if __name__ == "__main__":
    unittest.main()
