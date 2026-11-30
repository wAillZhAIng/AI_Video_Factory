"""Boundary tests for Factory-approved inputs to the native VideoFusion worker."""
import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from app.integrations.videofusion_native_bootstrap import (
    FACTORY_SCHEMA,
    MANIFEST_NAME,
    SOURCE_TYPE,
    WATERMARK_ATTESTATION,
    reviewed_handoff_store,
)


class NativeStoreBoundary:
    def __init__(self, inbox_path, native_entries=()):
        self.inbox_path = inbox_path
        self.native_entries = native_entries

    def entries(self):
        return self.native_entries

    def _verified_source(self, row, downloads):
        return (row, downloads)


class ReviewedHandoffStoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        self.inbox = self.root / "collector.json"
        self.manifest = self.root / MANIFEST_NAME
        self.store = reviewed_handoff_store(NativeStoreBoundary, self.root)(
            self.inbox, native_entries=[{"handoff_id": "existing-native", "authorization": {}}])
        self.entry = self.fixture("tsk-from-review")

    def fixture(self, task_id):
        data = b"fixture video bytes for " + task_id.encode()
        sha256 = hashlib.sha256(data).hexdigest()
        source = self.root / "projects" / "test" / "tasks" / task_id / "source" / sha256 / "Original.mp4"
        source.parent.mkdir(parents=True)
        source.write_bytes(data)
        reference = self.root / "collector_inputs" / "reference.png"
        reference.parent.mkdir(exist_ok=True)
        reference.write_bytes(b"fixture reference bytes")
        context_id, video_id = "a" * 24, "12345678"
        handoff = hashlib.sha256(f"{context_id}|{video_id}|{sha256}".encode()).hexdigest()
        return {
            "handoff_id": handoff, "country": "Mexico", "keyword": "Fixture", "context_id": context_id,
            "source_document": "test", "source_row": 1, "video_id": video_id,
            "video_url": f"https://www.tiktok.com/@example/video/{video_id}", "author": "example",
            "screening": {"decision": "manual_review"}, "source_video": str(source), "source_sha256": sha256,
            "reference_images": [{"path": str(reference), "sha256": hashlib.sha256(reference.read_bytes()).hexdigest()}],
            "authorization": {"source_type": SOURCE_TYPE, "watermark_attestation": WATERMARK_ATTESTATION,
                              "authorization_reference": "review-fixture", "source_asset_id": "ast-fixture",
                              "task_id": task_id, "review_fingerprint": "b" * 64},
        }

    def publish(self, *entries):
        pending = self.manifest.with_suffix(".tmp")
        pending.write_text(json.dumps({"schema": FACTORY_SCHEMA, "entries": entries}))
        pending.replace(self.manifest)

    def operator_entry(self):
        row = copy.deepcopy(self.entry)
        source = Path(row["source_video"])
        run_source = source.parent.parent / "run-adopted" / "Source.mp4"
        run_source.parent.mkdir()
        run_source.write_bytes(source.read_bytes())
        row["source_video"] = str(run_source)
        row["authorization"] = {"source_type": "factory_operator_adoption",
                                "watermark_attestation": "not_independently_verified",
                                "authorization_reference": "adoption-fixture",
                                "source_asset_id": "ast-fixture", "task_id": "tsk-from-review"}
        row["screening"] = {"decision": "operator_adopted", "decision_reason": "asset_workflow_manual_start"}
        proof = {key: row[key] for key in ("screening", "context_id", "video_id", "handoff_id",
                                         "source_sha256", "reference_images", "authorization")}
        row["authorization"]["adoption_fingerprint"] = hashlib.sha256(
            json.dumps(proof, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        return row

    @staticmethod
    def with_digest(row):
        digest = hashlib.sha256(
            json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return {**row, "source_entry_sha256": digest}

    def test_new_factory_manifest_is_seen_without_a_collector_manifest(self):
        first = self.store.inbox_path.stat().st_mtime_ns
        self.publish(self.entry)
        self.assertNotEqual(first, self.store.inbox_path.stat().st_mtime_ns)
        self.assertEqual(self.store.entries(), [self.with_digest(self.entry), {"handoff_id": "existing-native", "authorization": {}}])
        self.inbox.write_text("collector changes also refresh native media")
        self.assertNotEqual(self.store.inbox_path.stat().st_mtime_ns[0], None)

    def test_export_rechecks_current_authorization_and_exact_source_hash(self):
        self.publish(self.entry)
        self.assertEqual(self.store._verified_source(self.entry, self.root), Path(self.entry["source_video"]))
        revoked = copy.deepcopy(self.entry)
        revoked["authorization"]["review_fingerprint"] = "c" * 64
        self.publish(revoked)
        with self.assertRaisesRegex(ValueError, "FACTORY_WATERMARK_HANDOFF_CHANGED"):
            self.store._verified_source(self.entry, self.root)
        self.assertEqual(len(self.store.entries()), 2)
        Path(self.entry["source_video"]).write_bytes(b"replacement")
        self.assertEqual(len(self.store.entries()), 1)

    def test_other_task_and_nonhuman_attestation_cannot_admit_source(self):
        wrong_task, wrong_attestation = (copy.deepcopy(self.entry) for _ in range(2))
        wrong_task["authorization"]["task_id"] = "tsk-another"
        wrong_attestation["authorization"]["watermark_attestation"] = "creator_original_clean"
        self.publish(wrong_task, wrong_attestation)
        self.assertEqual(self.store.entries(), [{"handoff_id": "existing-native", "authorization": {}}])

    def test_manual_adoption_keeps_authorization_when_source_also_appears_in_collector(self):
        row = self.operator_entry()
        self.store.native_entries = [self.entry]
        self.publish(row)
        self.assertEqual(self.store.entries(), [self.with_digest(row)])
        self.assertEqual(self.store._verified_source(self.with_digest(row), self.root, operator=True), Path(row["source_video"]))

        self.publish(self.entry)
        with self.assertRaisesRegex(ValueError, "FACTORY_OPERATOR_HANDOFF_CHANGED"):
            self.store._verified_source(row, self.root)

    def test_manual_adoption_rejects_stale_fingerprint_and_file_outside_owner(self):
        row = self.operator_entry()
        changed, wrong_owner = (copy.deepcopy(row) for _ in range(2))
        changed["authorization"]["source_asset_id"] = "ast-substitute"
        other_source = self.root / "projects" / "test" / "tasks" / "tsk-another" / "source" / "Source.mp4"
        other_source.parent.mkdir(parents=True)
        other_source.write_bytes(Path(row["source_video"]).read_bytes())
        wrong_owner["source_video"] = str(other_source)
        self.publish(changed, wrong_owner)
        self.assertEqual(self.store.entries(), [{"handoff_id": "existing-native", "authorization": {}}])
