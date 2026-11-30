"""Version tickets must preserve source ownership and active production.

All media, database and queue records are synthetic. No provider is dispatched.
"""
import copy
import hashlib
import json
import shutil
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app.integrations.videofusion_import import VERSION_QUEUE_KEY, _approval_version_id
from app.integrations.asset_registry import file_hash
from app.domain import now
from tests import test_videofusion_admission as fixtures


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "local media tools required")
class VideoFusionVersionImportTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.VideoFusionAdmissionTests.asyncSetUp
    ffmpeg = fixtures.VideoFusionAdmissionTests.ffmpeg
    write_inbox = fixtures.VideoFusionAdmissionTests.write_inbox
    write_packet = fixtures.VideoFusionAdmissionTests.write_packet

    def version(self, job="c" * 32):
        packet = copy.deepcopy(self.packet)
        packet.update(schema="videofusion.person-approved.v2", source_handoff_id=packet["handoff_id"],
                      video_fusion_job_id=job)
        packet["video_fusion_review"].update(video_fusion_job_id=job, reviewed_at=2)
        packet["approval_version_id"] = _approval_version_id(packet)
        destination = self.service.root / packet["approval_version_id"]
        shutil.copytree(self.path.parent, destination)
        path = destination / self.path.name
        path.write_text(json.dumps(packet))
        return path, packet

    @staticmethod
    def without_version_queue(state):
        state = copy.deepcopy(state)
        for task in state["tasks"]:
            context = task.get("context", {})
            production = context.get("production", {})
            production.pop(VERSION_QUEUE_KEY, None)
            if not production:
                context.pop("production", None)
        return state

    def complete_current_locally(self):
        def finish(state):
            for task in state["tasks"]:
                task["status"] = "COMPLETED"
                for group in task.get("context", {}).get("person_serial_queues", []):
                    group["status"] = "COMPLETED"
            for batch in state["batches"]:
                batch["status"] = "COMPLETED"
            for run in state["runs"]:
                if run["status"] in {"queued", "running", "verifying"}:
                    run["status"] = "success"
        self.repository.mutate(finish)

    async def test_two_versions_reuse_source_keep_old_reviews_and_import_only_when_idle(self):
        old_path, old_packet = self.version()
        old_bytes = old_path.read_bytes()
        first = await self.service.import_packet(old_path)
        before = self.repository.state()
        first_source = next(row for row in before["assets"] if row["type"] == "source")
        source_admission = copy.deepcopy(before["tasks"][0]["context"]["videofusion_source_admission"])
        new_path, new_packet = self.version("d" * 32)
        with patch.object(self.service.person_importer, "import_exported_person", wraps=self.service.person_importer.import_exported_person) as upload, \
                patch.object(self.production, "person_version_decision", wraps=self.production.person_version_decision) as decide:
            waiting = await self.service.import_packet(new_path)
        self.assertEqual(waiting["status"], "WAITING_IMPORT")
        self.assertFalse(waiting["adopted"])
        self.assertIsNone(waiting["asset_id"])
        upload.assert_not_called()
        decide.assert_not_called()
        self.assertEqual(self.without_version_queue(self.repository.state()), self.without_version_queue(before))
        self.assertTrue(self.service._pending_version_path(new_path))
        self.assertEqual(old_path.read_bytes(), old_bytes)

        self.complete_current_locally()
        second = await self.service.import_packet(new_path)
        self.assertEqual(second["status"], "QUEUED")
        self.assertEqual(second["task_id"], first["task_id"])
        self.assertNotEqual(second["asset_id"], first["asset_id"])
        after = self.repository.state()
        self.assertEqual(len(after["tasks"]), 1)
        self.assertEqual([row for row in after["assets"] if row["type"] == "source"], [first_source])
        self.assertEqual(after["tasks"][0]["context"]["videofusion_source_admission"], source_admission)
        self.assertEqual([row for row in after["reviews"] if row["asset_id"] == first["asset_id"]],
                         [row for row in before["reviews"] if row["asset_id"] == first["asset_id"]])
        self.assertEqual(len([row for row in after["reviews"] if row["status"] == "approved"]), 2)
        self.assertEqual({row["entity_id"] for row in after["audits"] if row["action"] == "videofusion.person_imported"},
                         {old_packet["approval_version_id"], new_packet["approval_version_id"]})
        # Retrying an older version must not select it over the newer mother.
        repeated = await self.service.import_packet(old_path)
        self.assertEqual(repeated, first)
        self.assertEqual(self.repository.state()["tasks"][0]["context"]["production"]["current_person_asset_id"], second["asset_id"])
        self.assertEqual(old_path.read_bytes(), old_bytes)

    async def test_same_version_retry_and_changed_packet_are_not_reapproved(self):
        path, packet = self.version()
        first = await self.service.import_packet(path)
        state = self.repository.state()
        with patch.object(self.service.person_importer, "import_exported_person", wraps=self.service.person_importer.import_exported_person) as upload, \
                patch.object(self.production, "person_version_decision", wraps=self.production.person_version_decision) as decide:
            repeated = await self.service.import_packet(path)
        self.assertEqual(repeated, first)
        upload.assert_not_called()
        decide.assert_not_called()
        self.assertEqual(state["assets"], self.repository.state()["assets"])
        self.assertEqual(state["reviews"], self.repository.state()["reviews"])
        self.assertEqual(state["audits"], self.repository.state()["audits"])
        packet["video_fusion_review"]["reviewed_at"] = 3
        path.write_text(json.dumps(packet))
        with self.assertRaisesRegex(HTTPException, "VIDEO_FUSION_HANDOFF_PACKET_CHANGED"):
            await self.service.import_packet(path)

    async def test_legacy_source_ticket_stays_readable_next_version_is_separate(self):
        legacy_bytes = self.path.read_bytes()
        legacy = await self.service.import_packet(self.path)
        first_audit = copy.deepcopy(next(row for row in self.repository.state()["audits"]
            if row["action"] == "videofusion.person_imported"))
        path, _ = self.version()
        self.assertEqual((await self.service.import_packet(path))["status"], "WAITING_IMPORT")
        self.complete_current_locally()
        newer = await self.service.import_packet(path)
        self.assertEqual(newer["task_id"], legacy["task_id"])
        self.assertNotEqual(newer["asset_id"], legacy["asset_id"])
        self.assertEqual(self.path.read_bytes(), legacy_bytes)
        self.assertIn(first_audit, self.repository.state()["audits"])

    async def test_unresolved_external_request_waits_without_upload_or_mother_change(self):
        old_path, _ = self.version()
        first = await self.service.import_packet(old_path)
        self.complete_current_locally()
        def unknown(state):
            state["tasks"][0]["context"]["production"]["waiting"] = {
                "reason": "UNKNOWN_EXTERNAL_REQUEST", "stage": "background", "request_id": "fixture-only"}
        self.repository.mutate(unknown)
        before = self.repository.state()
        path, _ = self.version("d" * 32)
        with patch.object(self.service.person_importer, "import_exported_person", wraps=self.service.person_importer.import_exported_person) as upload:
            result = await self.service.import_packet(path)
        self.assertEqual(result["status"], "WAITING_IMPORT")
        self.assertTrue(result["wait_reason"].startswith("UNKNOWN_EXTERNAL_REQUEST"))
        upload.assert_not_called()
        self.assertEqual(self.without_version_queue(self.repository.state()), self.without_version_queue(before))
        self.assertEqual(self.repository.state()["tasks"][0]["context"]["production"]["current_person_asset_id"], first["asset_id"])

    async def test_changed_source_cannot_create_another_task_or_version(self):
        path, _ = self.version()
        await self.service.import_packet(path)
        before = self.repository.state()
        new_path, packet = self.version("d" * 32)
        packet["context_id"] = "f" * 24
        new_path.write_text(json.dumps(packet))
        with self.assertRaisesRegex(HTTPException, "VIDEO_FUSION_HANDOFF_IDENTITY_MISMATCH"):
            await self.service.import_packet(new_path)
        self.assertEqual(self.repository.state(), before)

    async def test_new_hash_for_same_canonical_video_cannot_create_duplicate_source_task(self):
        path, _ = self.version()
        await self.service.import_packet(path)
        before = self.repository.state()
        new_path, packet = self.version("d" * 32)
        source = new_path.parent / packet["source_video"]
        with source.open("ab") as stream:
            stream.write(b"changed-source-fixture")
        packet["source_sha256"] = file_hash(source)
        packet["handoff_id"] = hashlib.sha256("|".join(packet[key] for key in
            ("context_id", "video_id", "source_sha256")).encode()).hexdigest()
        packet["source_handoff_id"] = packet["handoff_id"]
        packet["video_fusion_review"].update(handoff_id=packet["handoff_id"], source_sha256=packet["source_sha256"])
        packet["approval_version_id"] = _approval_version_id(packet)
        destination = new_path.parent.with_name(packet["approval_version_id"])
        new_path.parent.rename(destination)
        new_path = destination / new_path.name
        new_path.write_text(json.dumps(packet))
        with self.assertRaisesRegex(HTTPException, "VIDEO_FUSION_CANONICAL_SOURCE_CONFLICT"):
            await self.service.import_packet(new_path)
        self.assertEqual(self.repository.state(), before)

    async def test_active_run_or_batch_alone_preserves_pending_version(self):
        path, _ = self.version()
        _, verified = self.service._read_packet(path)
        task, source = self.service._resolve_packet_source(verified, already_imported=False)
        for kind in ("task", "run", "batch"):
            with self.subTest(activity=kind):
                def active(state):
                    state["tasks"][0]["status"] = "RUNNING" if kind == "task" else "COLLECTED"
                    state["runs"][0]["status"] = "running" if kind == "run" else "success"
                    state["batches"] = ([{"id": "fixture-batch", "task_ids": [task["id"]], "status": "RUNNING",
                                         "items": [], "created_at": now(), "updated_at": now()}] if kind == "batch" else [])
                self.repository.mutate(active)
                before = self.repository.state()
                with patch.object(self.service.person_importer, "import_exported_person", wraps=self.service.person_importer.import_exported_person) as upload:
                    result = await self.service.import_packet(path)
                self.assertEqual(result["status"], "WAITING_IMPORT")
                upload.assert_not_called()
                self.assertEqual(self.without_version_queue(self.repository.state()), self.without_version_queue(before))
                self.assertFalse(any(row["type"] == "person" for row in self.repository.state()["assets"]))

    async def test_approval_commit_receipt_recovers_after_operational_response_is_lost(self):
        path, packet = self.version()
        first = await self.service.import_packet(path)
        def interrupted(state):
            entry = state["tasks"][0]["context"]["production"][VERSION_QUEUE_KEY][packet["approval_version_id"]]
            entry.update(status="IMPORTED_WAITING_PRODUCTION")
            entry.pop("response", None)
        self.repository.mutate(interrupted)
        before = self.repository.state()
        repeated = await self.service.import_packet(path)
        self.assertEqual(repeated, first)
        self.assertEqual(before["audits"], self.repository.state()["audits"])
        self.assertEqual(before["reviews"], self.repository.state()["reviews"])

