"""Retired handoffs must fail before changing synthetic media or authorization."""
import copy
import json
import shutil
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app import models
from app.integrations.videofusion_import import bind_production_permit
from app.integrations.videofusion_production_permit import LIMIT_POLICY, PRODUCTION_SCOPE
from tests import test_videofusion_admission as fixtures


MARKER = {"version": 1, "operation_id": "a" * 32, "retired_at": "2026-11-18T00:00:00+00:00",
          "execution_disabled": True, "reason": "protected_history", "targets_sha256": "b" * 64,
          "evidence_sha256": "c" * 64}


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "local media tools required")
class VideoFusionRetirementTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.VideoFusionAdmissionTests.asyncSetUp
    ffmpeg = fixtures.VideoFusionAdmissionTests.ffmpeg
    write_inbox = fixtures.VideoFusionAdmissionTests.write_inbox
    write_packet = fixtures.VideoFusionAdmissionTests.write_packet
    configure_production_permit = fixtures.VideoFusionAdmissionTests.configure_production_permit

    def authorize(self):
        permit = self.configure_production_permit()
        directory = self.service.settings.storage_root / "external_budget"
        directory.mkdir(exist_ok=True)
        (directory / "active.json").write_text(json.dumps({"id": "auth-existing", "status": "APPROVED",
            "scope": PRODUCTION_SCOPE, "limit_policy": LIMIT_POLICY, "limits": {"prompt": None, "background": None},
            "task_ids": ["tsk-existing"]}))
        (directory / "auth-existing.json").write_text('{"requests":[]}')
        return permit

    def retire(self, task_id, *, malformed=False, batch=False):
        # Simulate the offline manager, without repository mutation shortcuts.
        with Session(self.repository.engine) as session:
            if batch:
                session.add(models.ProductionBatch(id="batch-retired", status="COMPLETED", task_ids=[task_id],
                    items=[], active_task_id=None, summary={"history_retirement": {**MARKER, "members_sha256": "d" * 64}},
                    created_at=models.utc_now(), updated_at=models.utc_now()))
            else:
                task = session.get(models.Task, task_id)
                task.context = {**task.context, "history_retirement": None if malformed else copy.deepcopy(MARKER)}
            session.commit()

    def evidence(self):
        roots = (self.path.parent, self.service.settings.storage_root, self.downloads)
        return {path: path.read_bytes() for root in roots for path in root.rglob("*") if path.is_file()} | {
            self.root / "videofusion_production_permit.json":
                (self.root / "videofusion_production_permit.json").read_bytes()
                if (self.root / "videofusion_production_permit.json").exists() else None,
            self.root / "videofusion_production_permit.applied.json":
                (self.root / "videofusion_production_permit.applied.json").read_bytes()
                if (self.root / "videofusion_production_permit.applied.json").exists() else None}

    async def assert_rejected_without_changes(self):
        before, files = self.repository.state(), self.evidence()
        self.production._process_event.reset_mock()
        with patch("app.integrations.videofusion_import.bind_production_permit", wraps=bind_production_permit) as binder, \
                patch.object(self.service.person_importer, "import_exported_person",
                             wraps=self.service.person_importer.import_exported_person) as upload, \
                patch.object(self.production, "person_version_decision",
                             wraps=self.production.person_version_decision) as decision:
            with self.assertRaises(HTTPException) as caught:
                await self.service.import_packet(self.path)
        self.assertEqual(caught.exception.status_code, 409)
        self.assertIn("HISTORY_RETIRED", str(caught.exception.detail))
        for name, actual, expected in (("permit binder", binder.call_count, 0), ("media upload", upload.call_count, 0),
                                       ("production decision", decision.call_count, 0),
                                       ("database", self.repository.state(), before), ("files", self.evidence(), files)):
            with self.subTest(guarantee=name):
                self.assertTrue(actual == expected, name)
        self.production._process_event.assert_not_awaited()

    async def test_existing_receipt_keeps_permit_authorization_ledger_and_media_unchanged(self):
        imported = await self.service.import_packet(self.path)
        self.authorize()
        self.retire(imported["task_id"])
        await self.assert_rejected_without_changes()

    async def test_malformed_marker_cannot_consume_permit_on_reimport(self):
        imported = await self.service.import_packet(self.path)
        self.authorize()
        self.retire(imported["task_id"], malformed=True)
        await self.assert_rejected_without_changes()

    async def test_retired_batch_alone_blocks_member_reimport_before_permit(self):
        imported = await self.service.import_packet(self.path)
        self.authorize()
        self.retire(imported["task_id"], batch=True)
        await self.assert_rejected_without_changes()

    async def test_admission_rejects_retired_owner_before_existing_media_verification(self):
        _, packet = self.service._read_packet(self.path)
        task, _ = self.service.admission.resolve(packet)
        self.retire(task["id"])
        before = self.repository.state()
        with patch.object(self.service.admission, "_verify_existing", wraps=self.service.admission._verify_existing) as verify:
            with self.assertRaisesRegex(HTTPException, "HISTORY_RETIRED"):
                self.service.admission.resolve(packet)
        verify.assert_not_called()
        self.assertEqual(self.repository.state(), before)

    async def test_first_import_rechecks_retirement_after_admission_before_upload(self):
        _, packet = self.service._read_packet(self.path)
        task, source = self.service.admission.resolve(packet)
        self.authorize()
        self.retire(task["id"])
        with patch.object(self.service.admission, "resolve", return_value=(task, source)):
            await self.assert_rejected_without_changes()

    async def test_existing_receipt_rechecks_live_batch_retirement_after_stale_admission(self):
        await self.service.import_packet(self.path)
        _, packet = self.service._read_packet(self.path)
        task, source = self.service.admission.resolve(packet, already_imported=True)
        self.authorize()
        self.retire(task["id"], batch=True)
        with patch.object(self.service.admission, "resolve", return_value=(task, source)):
            await self.assert_rejected_without_changes()

    async def test_bind_import_rechecks_retirement_before_manifest_write(self):
        _, packet = self.service._read_packet(self.path)
        task, source = self.service.admission.resolve(packet)
        result = await self.service.person_importer.import_exported_person(task["id"], packet, 32 * 1024 ** 3)
        self.authorize()
        self.retire(task["id"])
        before, files = self.repository.state(), self.evidence()
        with self.assertRaisesRegex(HTTPException, "HISTORY_RETIRED"):
            self.service._bind_import(task, source, result["asset"], packet)
        self.assertEqual(self.repository.state(), before)
        self.assertEqual(self.evidence(), files)

    async def test_http_import_rejects_retired_receipt_without_authorization_changes(self):
        from fastapi import FastAPI
        from httpx import ASGITransport, AsyncClient
        from app.integrations.videofusion_import import create_videofusion_import_router

        imported = await self.service.import_packet(self.path)
        self.authorize()
        self.retire(imported["task_id"])
        before, files = self.repository.state(), self.evidence()
        app = FastAPI()
        app.include_router(create_videofusion_import_router(self.service))
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://synthetic") as client:
            response = await client.post("/api/integrations/videofusion/import", json={"packet_path": str(self.path)})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json(), {"detail": "HISTORY_RETIRED"})
        self.assertEqual(self.repository.state(), before)
        self.assertEqual(self.evidence(), files)

    async def test_unrelated_retired_batch_does_not_block_valid_idempotent_import(self):
        imported = await self.service.import_packet(self.path)
        permit = self.authorize()
        self.retire("tsk-unrelated", batch=True)
        repeated = await self.service.import_packet(self.path)
        self.assertEqual(repeated, imported)
        self.assertFalse(permit.exists())
        self.assertTrue(permit.with_suffix(".applied.json").is_file())
