import asyncio
import copy
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from pydantic import ValidationError

from app.action_schemas import ReviewNote
from app.config import Settings
from app.domain import find, now
from app.integrations.asset_registry import file_hash
from app.integrations.collector_service import CollectorService
from app.integrations.contracts import CollectorResult
from app.integrations.legacy.collector_worker import verify_complete_download, write_json
from app.integrations.production_service import ProductionService
from app.integrations.production_readiness import STAGE_REQUIREMENTS
from app.integrations.review_service import RealReviewService
from app.integrations.source_review import WATERMARK_UNVERIFIED_MESSAGE
from app.repository import StateRepository


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "local media tools unavailable")
class SourceReviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.legacy = self.root / "legacy"
        self.storage = self.root / "factory"
        self.source = self.legacy / "downloads/source.mp4"
        self.source.parent.mkdir(parents=True)
        await asyncio.to_thread(subprocess.run, ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=size=64x64:rate=5:duration=1", "-c:v", "libx264", str(self.source)], check=True, capture_output=True)
        self.image = self.storage / "input.png"
        self.image.parent.mkdir()
        self.image.write_bytes(b"isolated-reference-not-production")
        self.settings = Settings(app_mode="integration", integration_dry_run=False, storage_root=self.storage,
            legacy_tiktok_auto_root=self.legacy, legacy_tiktok_auto_python=Path(sys.executable), database_url="sqlite:///" + str(self.root / "test.db"))
        self.repository = StateRepository(self.settings.database_url, Path(__file__).parents[1] / "app/seed.json")
        self.addCleanup(self.repository.engine.dispose)
        self.hub = SimpleNamespace(broadcast=AsyncMock())
        self.collector = CollectorService(self.repository, self.hub, self.settings)
        self.rules = {"source": str(self.legacy / "config.yaml"), "sha256": "unit-config", "read_only": True,
            "rules": {"min_views": 100, "min_likes": 0, "min_like_view_ratio": .01, "product_match_min_confidence": .85,
                "reference_product_match_required": "pass", "accepted_product_match": "pass", "accepted_ai_origin": "likely_real", "accepted_cutout_suitability": "pass",
                "accepted_require_cutout_suitability": True, "manual_review_on_uncertain": True, "vidbee_require_watermark_review": True}}
        self.collector.rules = lambda: copy.deepcopy(self.rules)
        created = await self.collector.create({"country": "MX", "keyword": "unit-product", "product_images": [str(self.image)], "source_document": "isolated-sheet", "source_row": 2,
            "video_id": "904", "video_url": "https://www.tiktok.com/@unit/video/904"})
        self.task_id = created["task_id"]
        self.context = self.collector.context(self.task_id)
        external = SimpleNamespace(task_id="unit-vidbee-original", status="completed", file_path=str(self.source), sha256=file_hash(self.source))
        pipeline = SimpleNamespace(config={"download_min_file_bytes": 1}, vidbee=SimpleNamespace(lookup_task=lambda _: SimpleNamespace(found=True, task=external, reason="isolated-same-file")))
        self.metadata = await asyncio.to_thread(verify_complete_download, pipeline,
            {"download_path": str(self.source), "download_source_type": "vidbee_automation", "vidbee_task_id": external.task_id}, external, self.legacy)
        self.result = CollectorResult.model_validate({**self.context, "video_id": "904", "video_url": "https://www.tiktok.com/@unit/video/904",
            "views": 100000, "likes": 2000, "reference_product_match": "pass", "product_match": "pass", "product_match_confidence": .95,
            "ai_origin": "likely_real", "cutout_suitability": "pass", "decision": "manual_review", "decision_reason": "watermark_unverified",
            "legacy_vidbee_task_id": external.task_id, "download_status": "completed", "source_asset_metadata": self.metadata,
            "legacy_csv_path": str(self.legacy / "output/candidates.csv"), "legacy_result_reference": {}}).model_dump(mode="json")
        self.run_id = "unit-original-collector-run"
        self.repository.mutate(lambda state: state["runs"].append({"id": self.run_id, "task_id": self.task_id, "stage": "collector", "status": "running", "provider": "LegacyCollectorAdapter", "progress": 0, "logs": [], "created_at": now(), "idempotency_key": self.task_id + ":collector:0"}))
        self.directory = self.storage / "projects" / self.context["project_id"] / "tasks" / self.task_id / "metadata"
        (self.directory / self.run_id).mkdir(parents=True)
        write_json(self.directory / self.run_id / "collector-result.json", self.result)
        self.origin_source = self.source
        self.origin_metadata = copy.deepcopy(self.metadata)
        self.collector._finish(self.task_id, self.run_id, self.result, {"pid": 12345, "exit_code": 0}, time.monotonic())
        self.asset = next(item for item in self.repository.state()["assets"] if item["task_id"] == self.task_id and item["type"] == "source")
        self.source = Path(self.asset["external_path"])
        self.metadata = copy.deepcopy(self.asset["probe_metadata"])
        report_path = self.directory / "legacy-work/data/semantic_analysis/unit-semantic/analysis.json"
        (report_path.parent / "attempt-001").mkdir(parents=True)
        report = {"analysis_status": "completed", "analysis_identity": "unit-semantic", "product_match": "pass", "ai_origin": "likely_real", "cutout_suitability": "pass"}
        write_json(report_path, report)
        write_json(report_path.parent / "attempt-001/response.json", {"status": "completed", "result": report})
        write_json(report_path.parent / "state.json", {"status": "completed", "identity": "unit-semantic", "result": report})
        image_fingerprint = hashlib.sha256(file_hash(self.image).encode()).hexdigest()[:16]
        row = {**self.context, "video_id": self.result["video_id"], "url": self.result["video_url"], "reference_image_fingerprint": image_fingerprint,
            "vidbee_task_id": external.task_id, "reference_product_match": "pass", "reference_product_confidence": .95, "analysis_status": "completed", "analysis_identity": "unit-semantic",
            "analysis_report": str(report_path), "product_match": "pass", "ai_origin": "likely_real", "cutout_suitability": "pass", "decision": "manual_review", "reason": "watermark_unverified", "error": WATERMARK_UNVERIFIED_MESSAGE}
        write_json(self.directory / "collector-state.json", {"status": "finished", "legacy_processing_entered": True,
            "identity": hashlib.sha256(json.dumps(self.context, ensure_ascii=False, sort_keys=True).encode()).hexdigest(), "row": row,
            "recovery_evidence": {**self.context, "config_sha256": "unit-config", "reference_image_fingerprint": image_fingerprint,
                "video_id": self.result["video_id"], "video_url": self.result["video_url"], "vidbee_task_id": external.task_id}})
        self.production = ProductionService(self.repository, self.hub, self.settings, self.collector)
        self.repository.mutate(lambda state: state["settings"].update(production_policy={"auto_advance": False}))
        self.review = RealReviewService(self.production)
        self.verify_calls = []
        async def verify(context, row, directory):
            self.verify_calls.append(copy.deepcopy(row))
            directory.mkdir(parents=True)
            return {"status": "READY", "asset": copy.deepcopy(self.metadata), "_process": {"pid": 54321, "exit_code": 0, "duration_ms": 10, "started_at": 1791390000, "finished_at": 1791390000.01}}
        self.production.vidbee.verify_completed_once = verify
        self.review_id = self.production.source_review.register_pending(self.task_id)

    async def test_pending_registration_is_idempotent_and_never_a_final_asset(self):
        first = self.repository.state()
        self.assertEqual(self.production.source_review.register_pending(self.task_id), self.review_id)
        state = self.repository.state()
        self.assertEqual(state, first)
        self.assertEqual(find(state, "reviews", self.review_id)["issues"], ["WATERMARK_UNVERIFIED"])
        self.assertEqual(find(state, "tasks", self.task_id)["status"], "WAITING_REVIEW")
        self.assertEqual(len([asset for asset in state["assets"] if asset["task_id"] == self.task_id]), 1)
        self.assertEqual(len([run for run in state["runs"] if run["task_id"] == self.task_id]), 1)
        self.assertFalse(self.verify_calls)

    async def test_human_confirmation_required_and_strict_boolean(self):
        for payload in ({}, {"confirmed_full_video_watermark_free": False}, {"confirmed_full_video_watermark_free": "true"}, {"confirmed_full_video_watermark_free": 1}):
            with self.subTest(payload=payload), self.assertRaises(HTTPException):
                await self.review.action("approve", self.review_id, payload)
        self.assertFalse(self.verify_calls)
        with self.assertRaises(ValidationError):
            ReviewNote.model_validate({"confirmed_full_video_watermark_free": "true"})

    async def test_approval_is_source_only_persistent_and_never_changes_ai_decision(self):
        original = copy.deepcopy(find(self.repository.state(), "tasks", self.task_id)["collector_result"])
        response = await self.review.action("approve", self.review_id, {"confirmed_full_video_watermark_free": True, "note": "isolated human confirmation"})
        self.assertEqual(response["scope"], "SOURCE_WATERMARK_ONLY")
        state = self.repository.state()
        task = find(state, "tasks", self.task_id)
        self.assertEqual(task["status"], "COLLECTED")
        self.assertEqual(task["current_stage"], "download")
        self.assertEqual(task["collector_result"], original)
        self.assertFalse(task["context"].get("production", {}).get("review_approved"))
        self.assertFalse(any(asset["task_id"] == self.task_id and asset["type"] == "final" for asset in state["assets"]))
        self.assertEqual(self.production.summary([self.task_id])["accepted_count"], 0)
        self.assertEqual(self.production.summary([self.task_id])["approved_source_count"], 1)
        self.assertEqual(len(self.verify_calls), 0)
        verifier = next(run for run in state["runs"] if run["task_id"] == self.task_id and run["provider"] == "ManagedSourceSnapshot")
        self.assertIsNone(verifier["pid"])
        restarted = StateRepository(self.settings.database_url, Path(__file__).parents[1] / "app/seed.json")
        try:
            self.assertEqual(find(restarted.state(), "tasks", self.task_id)["context"]["source_watermark_reviews"], task["context"]["source_watermark_reviews"])
        finally:
            restarted.engine.dispose()
        with self.assertRaises(HTTPException):
            await self.review.action("approve", self.review_id, {"confirmed_full_video_watermark_free": True})

    async def test_source_retry_or_cutout_fix_is_not_available_and_rejection_keeps_media(self):
        for action in ("retry", "reprocess", "fix"):
            with self.subTest(action=action), self.assertRaises(HTTPException):
                await self.review.action(action, self.review_id, {})
        await self.review.action("reject", self.review_id, {"note": "watermark visible"})
        self.assertEqual(find(self.repository.state(), "tasks", self.task_id)["status"], "REJECTED")
        self.assertTrue(self.source.is_file())
        self.assertEqual(file_hash(self.source), self.asset["sha256"])
        self.assertEqual(self.production.summary([self.task_id])["accepted_count"], 0)
        self.assertFalse(self.verify_calls)

    async def test_intake_commits_source_approval_and_entry_before_wake(self):
        entry = {"id": "source-intake", "message": "queued"}
        def record(state, task, asset_id, review_id):
            self.assertEqual(task["id"], self.task_id)
            self.assertEqual(asset_id, self.asset["id"])
            self.assertEqual(review_id, self.review_id)
            self.assertEqual(find(state, "reviews", review_id)["status"], "approved")
            self.assertTrue(any(row["action"] == "source.watermark.approve" and row["entity_id"] == review_id for row in state["audits"]))
            task["context"]["review_intake"] = entry
            return entry
        wake_calls = []
        def wake():
            self.assertEqual(self.repository.read_task(self.task_id)["context"]["review_intake"], entry)
            self.assertEqual(self.production.source_review.approval_record(self.task_id)["review_id"], self.review_id)
            wake_calls.append(True)
        service = RealReviewService(self.production, intake=SimpleNamespace(record_source_approval=record, wake=wake))
        self.production.continue_task = AsyncMock(side_effect=AssertionError("must not bypass queue"))
        result = await service.action("approve", self.review_id, {"confirmed_full_video_watermark_free": True})
        self.assertEqual(result["queue_entry"], entry)
        self.assertEqual(result["message"], "queued")
        self.assertNotIn("accepted", result)
        self.assertEqual(wake_calls, [True])

    async def test_failed_intake_rolls_back_source_review_decision(self):
        def record(state, task, asset_id, review_id):
            task["context"]["review_intake"] = {"id": "tentative"}
            raise HTTPException(409, "queue transaction failed")
        def wake():
            self.fail("must not wake after transaction failure")
        service = RealReviewService(self.production, intake=SimpleNamespace(record_source_approval=record, wake=wake))
        with self.assertRaises(HTTPException):
            await service.action("approve", self.review_id, {"confirmed_full_video_watermark_free": True})
        self.assertEqual(find(self.repository.state(), "reviews", self.review_id)["status"], "pending")
        self.assertNotIn("review_intake", self.repository.read_task(self.task_id)["context"])

    async def test_source_approval_resumes_only_existing_exact_ai_handoff(self):
        person_id = "current-person"
        run_id = "prior-ai-person-ready"
        def seed(state):
            context = find(state, "tasks", self.task_id)["context"]
            context.setdefault("production", {}).update(
                current_person_asset_id=person_id,
                ai_person_handoff={"status": "PENDING", "person_asset_id": person_id, "run_id": run_id,
                                   "source_asset_id": self.asset["id"], "source_sha256": self.asset["sha256"]},
            )
            context["ai_cutout_jobs"] = [{"run_id": run_id, "status": "PERSON_READY"}]
        self.repository.mutate(seed)
        self.production.ai_person_handoff_resume = AsyncMock(return_value={"status": "WAITING_QUEUE"})
        self.production.continue_task = AsyncMock(side_effect=AssertionError("must not bypass queue"))
        intake = SimpleNamespace(record_source_approval=lambda *args: None)
        result = await RealReviewService(self.production, intake=intake).action(
            "approve", self.review_id, {"confirmed_full_video_watermark_free": True},
        )
        self.assertEqual(result["status"], "WAITING_QUEUE")
        self.production.ai_person_handoff_resume.assert_awaited_once_with(task_id=self.task_id, expected_run_id=run_id)

    async def test_unknown_external_or_non_watermark_manual_cannot_be_approved(self):
        def unknown(state):
            state["runs"].append({"id": "unit-unknown-request", "task_id": self.task_id, "stage": "background", "provider": "BackgroundRPAAdapter", "status": "failed", "progress": 0, "logs": [], "created_at": now(), "error_code": "UNKNOWN_EXTERNAL_REQUEST"})
        self.repository.mutate(unknown)
        with self.assertRaises(HTTPException):
            await self.review.action("approve", self.review_id, {"confirmed_full_video_watermark_free": True})
        self.assertFalse(self.verify_calls)
        self.repository.mutate(lambda state: (state["runs"].pop(), find(state, "tasks", self.task_id)["collector_result"].update(decision_reason="semantic_uncertain")))
        with self.assertRaises(HTTPException):
            await self.review.action("approve", self.review_id, {"confirmed_full_video_watermark_free": True})

    async def test_changed_source_images_rules_context_or_analysis_invalidate_approval(self):
        await self.review.action("approve", self.review_id, {"confirmed_full_video_watermark_free": True})
        report = self.directory / "legacy-work/data/semantic_analysis/unit-semantic/analysis.json"
        self.source.chmod(0o600)  # simulate privileged/corrupting edits despite immutable default permissions
        for changed in ("source", "image", "rules", "context", "analysis"):
            source_bytes, image_bytes, report_bytes = self.source.read_bytes(), self.image.read_bytes(), report.read_bytes()
            with self.subTest(changed=changed):
                if changed == "source":
                    self.source.write_bytes(b"changed-source")
                elif changed == "image":
                    self.image.write_bytes(b"changed-image")
                elif changed == "rules":
                    self.rules["sha256"] = "changed-rule-file"
                elif changed == "context":
                    self.repository.mutate(lambda state: find(state, "tasks", self.task_id)["context"]["task_context"].update(source_row=9))
                else:
                    report.write_text("{}")
                with self.assertRaises((HTTPException, ValueError, KeyError)):
                    await self.production.source_review.validate_approval(self.task_id)
                self.assertEqual(len(self.verify_calls), 0, "managed source must not invoke an external checker")
            self.source.write_bytes(source_bytes)
            os.utime(self.source, ns=(self.metadata["mtime_ns"], self.metadata["mtime_ns"]))
            self.image.write_bytes(image_bytes)
            report.write_bytes(report_bytes)
            self.rules["sha256"] = "unit-config"
            self.repository.mutate(lambda state: find(state, "tasks", self.task_id)["context"]["task_context"].update(source_row=2))

    async def test_production_resume_uses_approved_source_without_collector_or_paid_requests(self):
        await self.review.action("approve", self.review_id, {"confirmed_full_video_watermark_free": True})
        self.production.readiness.check = AsyncMock(return_value={"ready": True, "checks": [{"name": name, "status": "READY"} for name in set().union(*STAGE_REQUIREMENTS.values())]})
        queued = await self.production.start([self.task_id])
        self.production.cancels[queued["batch_id"]] = threading.Event()
        self.production._checkpoint = AsyncMock()
        self.production._stage = AsyncMock(return_value={"status": "WAITING"})
        self.collector.queue = AsyncMock(side_effect=AssertionError("must not search or re-analyze"))
        self.production._video_stage = AsyncMock(side_effect=AssertionError("must not execute paid or cutout in this test"))
        await self.production._task(queued["batch_id"], self.task_id)
        self.collector.queue.assert_not_awaited()
        self.production._video_stage.assert_not_awaited()
        self.assertEqual(self.production._stage.await_args.args[2], "download")
        self.assertEqual(len(self.verify_calls), 0)
        self.assertEqual(find(self.repository.state(), "tasks", self.task_id)["collector_result"]["decision"], "manual_review")

    def use_legacy_source_fixture(self):
        # Model a historical registration; production never silently migrates it.
        def legacy_fixture(state):
            asset = find(state, "assets", self.asset["id"])
            asset.update(external_path=str(self.origin_source), storage_path=str(self.origin_source), probe_metadata=self.origin_metadata)
            asset["legacy_reference"].pop("source_snapshot", None)
            task = find(state, "tasks", self.task_id)
            task["collector_result"]["source_asset_metadata"] = copy.deepcopy(self.origin_metadata)
            task["context"]["source_watermark_reviews"] = []
            state["reviews"] = [row for row in state["reviews"] if row["task_id"] != self.task_id]
        self.repository.mutate(legacy_fixture)
        self.source = self.origin_source
        self.metadata = self.origin_metadata
        self.asset = find(self.repository.state(), "assets", self.asset["id"])
        self.review_id = self.production.source_review.register_pending(self.task_id)

    async def test_changed_vidbee_association_fails_approval_and_preserves_verification_run(self):
        # Historical legacy-path assets still require a live same-file VidBee receipt.
        self.use_legacy_source_fixture()
        async def mismatch(context, row, directory):
            directory.mkdir(parents=True)
            metadata = copy.deepcopy(self.metadata)
            metadata["download_verification"]["task_id"] = "different-external-task"
            return {"status": "READY", "asset": metadata, "_process": {"pid": 54321, "exit_code": 0, "duration_ms": 10}}
        self.production.vidbee.verify_completed_once = mismatch
        with self.assertRaises(HTTPException):
            await self.review.action("approve", self.review_id, {"confirmed_full_video_watermark_free": True})
        state = self.repository.state()
        self.assertEqual(find(state, "reviews", self.review_id)["status"], "pending")
        self.assertEqual(find(state, "tasks", self.task_id)["status"], "WAITING_REVIEW")
        self.assertEqual(find(state, "runs", self.run_id)["status"], "success")
        verification = next(run for run in state["runs"] if run["task_id"] == self.task_id and run["provider"] == "VidbeeDownloaderAdapter")
        self.assertEqual(verification["status"], "failed")
        self.assertEqual(verification["error_code"], "SOURCE_REVIEW_DOWNLOAD_NOT_VERIFIED")

    async def legacy_replay_from_new_valid_path(self, *, change_old):
        self.use_legacy_source_fixture()
        original_asset = copy.deepcopy(self.asset)
        original_reviews = [row for row in self.repository.state()["reviews"] if row["task_id"] == self.task_id]
        incoming_path = self.origin_source.with_name("new-successful-download.mp4")
        incoming_path.write_bytes(self.origin_source.read_bytes())
        incoming_metadata = {**self.origin_metadata, "path": str(incoming_path), "mtime_ns": incoming_path.stat().st_mtime_ns}
        result = {**self.result, "source_asset_metadata": incoming_metadata}
        run_id = self.run_id + "-new-file"
        receipt_path = self.directory / run_id / "collector-result.json"
        receipt_path.parent.mkdir()
        write_json(receipt_path, result)
        self.repository.mutate(lambda state: state["runs"].append({"id": run_id, "task_id": self.task_id, "stage": "collector", "status": "running", "provider": "LegacyCollectorAdapter", "progress": 0, "logs": [], "created_at": now(), "idempotency_key": self.task_id + ":collector:new-file"}))
        if change_old == "missing":
            self.origin_source.unlink()
        elif change_old == "overwritten":
            self.origin_source.write_bytes(b"unrelated-new-file-at-old-filename")
        elif change_old == "mtime":
            os.utime(self.origin_source, ns=(self.origin_metadata["mtime_ns"] + 1000000000, self.origin_metadata["mtime_ns"] + 1000000000))
        result_before = copy.deepcopy(result)
        completed = self.collector._finish(self.task_id, run_id, result, {"pid": 23456, "exit_code": 0}, time.monotonic())
        self.assertEqual(result, result_before, "the new external response must remain unchanged")
        state = self.repository.state()
        self.assertEqual(find(state, "assets", self.asset["id"]), original_asset, "do not repair stale registrations by rewriting their identity")
        self.assertEqual(len([row for row in state["assets"] if row["task_id"] == self.task_id]), 1)
        self.assertEqual(find(state, "runs", self.run_id)["status"], "success")
        self.assertEqual(file_hash(incoming_path), self.origin_metadata["sha256"], "new valid download must remain untouched")
        if change_old:
            self.assertFalse(completed)
            self.assertEqual(find(state, "runs", run_id)["status"], "failed")
            self.assertEqual(find(state, "runs", run_id)["error_code"], "SOURCE_SNAPSHOT_LEGACY_SOURCE_CHANGED")
            self.assertEqual(find(state, "tasks", self.task_id)["status"], "FAILED")
            self.assertNotEqual(find(state, "tasks", self.task_id)["context"]["download_checkpoint"]["verification_run_id"], run_id)
            self.assertEqual([row for row in state["reviews"] if row["task_id"] == self.task_id], original_reviews)
        else:
            self.assertTrue(completed)
            self.assertEqual(find(state, "runs", run_id)["status"], "success")
            self.assertEqual(find(state, "tasks", self.task_id)["collector_result"]["source_asset_metadata"]["path"], str(self.origin_source))

    async def test_missing_legacy_asset_is_not_revived_by_new_success_at_another_path(self):
        await self.legacy_replay_from_new_valid_path(change_old="missing")

    async def test_overwritten_legacy_asset_is_not_revived_by_new_success_at_another_path(self):
        await self.legacy_replay_from_new_valid_path(change_old="overwritten")

    async def test_legacy_mtime_change_rejects_reuse_even_when_hash_matches_new_download(self):
        await self.legacy_replay_from_new_valid_path(change_old="mtime")

    async def test_unchanged_legacy_source_can_still_be_reused_after_new_same_hash_receipt(self):
        await self.legacy_replay_from_new_valid_path(change_old=None)

    async def test_same_run_result_replay_never_resets_task_or_duplicates_pending_review(self):
        before = self.repository.state()
        self.assertTrue(self.collector._finish(self.task_id, self.run_id, self.result, {"pid": 12345, "exit_code": 0}, time.monotonic()))
        self.assertEqual(self.repository.state(), before)
        self.assertEqual(self.production.source_review.register_pending(self.task_id), self.review_id)
        self.assertEqual(self.repository.state(), before)

    async def test_new_semantic_result_uses_latest_analysis_run_and_original_copy_receipt(self):
        new_result = copy.deepcopy(self.result)
        new_result["views"] += 10
        new_result["legacy_result_reference"]["semantic_retry"] = {"protocol": "isolated-unit"}
        run_id = self.run_id + "-semantic"
        result_path = self.directory / run_id / "collector-result.json"
        result_path.parent.mkdir()
        write_json(result_path, new_result)
        self.repository.mutate(lambda state: state["runs"].append({"id": run_id, "task_id": self.task_id, "stage": "collector", "status": "running", "provider": "LegacyCollectorAdapter", "progress": 0, "logs": [], "created_at": now(), "idempotency_key": self.task_id + ":semantic-protocol-retry:1"}))
        self.assertTrue(self.collector._finish(self.task_id, run_id, new_result, {"pid": 23456, "exit_code": 0}, time.monotonic()))
        evidence = self.production.source_review.evidence(self.task_id)
        self.assertEqual(evidence["origin_collector_run_id"], run_id)
        self.assertEqual(evidence["source_asset_id"], self.asset["id"])
        current = next(row for row in self.repository.state()["assets"] if row["id"] == self.asset["id"])
        self.assertEqual(current, self.asset)
        frozen_proof = json.loads(Path(current["probe_metadata"]["source_snapshot"]["path"]).read_text())
        self.assertEqual(frozen_proof["origin_collector_run_id"], self.run_id)
        self.assertEqual(len([row for row in self.repository.state()["assets"] if row["task_id"] == self.task_id]), 1)

    async def test_managed_production_download_uses_local_receipt_after_external_filename_overwrite(self):
        saved_copy = self.source.read_bytes()
        self.origin_source.write_bytes(b"a-new-video-at-the-shared-legacy-filename")
        await self.review.action("approve", self.review_id, {"confirmed_full_video_watermark_free": True})
        self.production.readiness.check = AsyncMock(return_value={"ready": True, "checks": [{"name": name, "status": "READY"} for name in set().union(*STAGE_REQUIREMENTS.values())]})
        queued = await self.production.start([self.task_id], stage="download")
        self.production.cancels[queued["batch_id"]] = threading.Event()
        self.production._checkpoint = AsyncMock()
        self.production.vidbee.verify = AsyncMock(side_effect=AssertionError("managed source must not invoke VidBee"))
        self.production.vidbee.verify_completed_once = AsyncMock(side_effect=AssertionError("managed source must not invoke VidBee"))
        self.production._video_stage = AsyncMock(side_effect=AssertionError("download-only test must not run cutout or paid models"))
        await self.production._task(queued["batch_id"], self.task_id)
        state = self.repository.state()
        checked = [row for row in state["runs"] if row["task_id"] == self.task_id and row["provider"] == "ManagedSourceSnapshot"][-1]
        self.assertEqual(checked["status"], "success")
        self.assertIsNone(checked["pid"], "in-process copy verification must not fabricate a subprocess")
        self.assertEqual(find(state, "tasks", self.task_id)["current_stage"], "download")
        self.assertEqual(Path(self.asset["external_path"]).read_bytes(), saved_copy)
        self.production.vidbee.verify.assert_not_awaited()
        self.production.vidbee.verify_completed_once.assert_not_awaited()
        self.production._video_stage.assert_not_awaited()
        verification = find(state, "tasks", self.task_id)["context"]["production"]["results"]["download"]
        self.assertEqual(verification["verification_scope"], "IMMUTABLE_SOURCE_COPY")
        self.assertFalse(verification["external_request_submitted"])

    async def test_snapshot_capture_failure_records_real_failure_without_source_or_review(self):
        created = await self.collector.create({"country": "MX", "keyword": "unit-other-video", "product_images": [str(self.image)],
            "source_document": "isolated-sheet", "source_row": 2, "video_id": "905", "video_url": "https://www.tiktok.com/@unit/video/905"})
        task_id = created["task_id"]
        context = self.collector.context(task_id)
        result = {**self.result, **context, "video_id": "905", "video_url": "https://www.tiktok.com/@unit/video/905"}
        run_id = "unit-copy-failed-run"
        self.repository.mutate(lambda state: state["runs"].append({"id": run_id, "task_id": task_id, "stage": "collector", "status": "running", "provider": "LegacyCollectorAdapter", "progress": 0, "logs": [], "created_at": now()}))
        with patch("app.integrations.collector_service.freeze_source", side_effect=OSError("isolated-copy-failure")):
            completed = self.collector._finish(task_id, run_id, result, {"pid": 12345, "exit_code": 0}, time.monotonic())
        self.assertFalse(completed)
        state = self.repository.state()
        self.assertEqual(find(state, "runs", run_id)["error_code"], "SOURCE_SNAPSHOT_CAPTURE_FAILED")
        self.assertEqual(find(state, "tasks", task_id)["status"], "FAILED")
        self.assertFalse([row for row in state["assets"] if row["task_id"] == task_id])
        self.assertFalse([row for row in state["reviews"] if row["task_id"] == task_id])
        self.assertTrue(self.origin_source.is_file())

    async def test_approval_expired_before_production_never_runs_a_paid_stage(self):
        await self.review.action("approve", self.review_id, {"confirmed_full_video_watermark_free": True})
        self.production.readiness.check = AsyncMock(return_value={"ready": True, "checks": [{"name": name, "status": "READY"} for name in set().union(*STAGE_REQUIREMENTS.values())]})
        queued = await self.production.start([self.task_id])
        self.production.cancels[queued["batch_id"]] = threading.Event()
        self.image.write_bytes(b"different-reference-after-human-approval")
        self.production._stage = AsyncMock(side_effect=AssertionError("expired source cannot enter another stage"))
        self.collector.queue = AsyncMock(side_effect=AssertionError("expired source cannot be rescreened automatically"))
        await self.production._task(queued["batch_id"], self.task_id)
        self.production._stage.assert_not_awaited()
        self.collector.queue.assert_not_awaited()
        self.assertEqual(find(self.repository.state(), "tasks", self.task_id)["status"], "WAITING_REVIEW")
        self.assertEqual(len(self.verify_calls), 0)


if __name__ == "__main__":
    unittest.main()
