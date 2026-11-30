import asyncio
import copy
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

import app
from app.integrations.asset_registry import file_hash
from app.integrations.external_budget import authorization_status
from app.integrations.production_service import ProductionService
from app.integrations.source_review import fingerprint
from app.integrations.videofusion_import import VideoFusionImportService, _approval_version_id
from app.integrations.videofusion_production_permit import IDENTITY_FIELDS, LIMIT_POLICY, PERMIT_FILE, PERMIT_SCHEMA, PRODUCTION_SCOPE
from app.integrations.videofusion_source_evidence import FACTORY_OPERATOR_ADOPTION_KEY, factory_operator_adoption_fingerprint
from app.integrations.videofusion_source_queue import KEY, PROVIDER
from app.repository import StateRepository


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "local media tools required")
class VideoFusionAdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.tiktok = self.root / "TikTok_Auto"
        self.downloads = self.tiktok / "downloads"
        self.downloads.mkdir(parents=True)
        self.inbox = self.tiktok / "output" / "videofusion_inbox.json"
        self.inbox.parent.mkdir()
        self.operator_sources = self.root / "operator_sources.json"
        storage = self.root / "storage"
        storage.mkdir()
        settings = SimpleNamespace(app_mode="integration", storage_root=storage,
            legacy_tiktok_auto_root=self.tiktok, legacy_video_auto_root=self.root / "video_auto",
            readonly_asset_roots=[], manual_import_max_bytes=20 * 1024 * 1024, quality_python=Path(sys.executable),
            legacy_video_timeout_seconds=60)
        approved = self.root / "approved"
        # The importer deliberately ignores old external-root environment
        # variables.  Point its workbench runtime root at this fixture instead.
        runtime_root = patch("app.integrations.videofusion_import.RUNTIME_ROOT", self.root)
        runtime_root.start()
        self.addCleanup(runtime_root.stop)
        env = patch.dict(os.environ, {"VIDEOFUSION_APPROVED_ROOT": str(self.root / "wrong-external-approved"),
            "VIDEOFUSION_OPERATOR_SOURCES": str(self.operator_sources),
            "TIKTOK_AUTO_VIDEOFUSION_INBOX": str(self.inbox), "TIKTOK_AUTO_DOWNLOADS_DIR": str(self.downloads)})
        env.start()
        self.addCleanup(env.stop)
        self.repository = StateRepository("sqlite:///" + str(self.root / "fixture.db"),
            Path(app.__file__).parent / "seed.json", app_mode="integration")
        self.addCleanup(self.repository.engine.dispose)
        self.production = ProductionService.__new__(ProductionService)
        self.production.repository = self.repository
        self.production.settings = settings
        from app.integrations.asset_registry import AssetRegistry
        self.production.registry = AssetRegistry(self.repository, settings)
        self.production.start_lock = asyncio.Lock()
        self.production._process_event = AsyncMock()
        # Commit the real production queue, but never dispatch a provider.
        self.production._schedule_person_serial_resume = lambda _queue_id: None
        self.service = VideoFusionImportService(self.repository, self.production, settings)

        source = self.downloads / "original.mp4"
        reference = self.tiktok / "product.png"
        await asyncio.to_thread(self.ffmpeg, "-f", "lavfi", "-i", "color=red:s=32x32:r=10:d=0.3",
            "-threads", "1", "-c:v", "libx264", str(source))
        await asyncio.to_thread(self.ffmpeg, "-f", "lavfi", "-i", "color=blue:s=32x32",
            "-frames:v", "1", "-threads", "1", str(reference))
        digest = file_hash(source)
        context_id = "a" * 24
        video_id = "12345678901"
        handoff = hashlib.sha256(f"{context_id}|{video_id}|{digest}".encode()).hexdigest()
        job_id = "b" * 32
        folder = approved / handoff
        folder.mkdir(parents=True)
        self.path = folder / "videofusion_approval.json"
        shutil.copyfile(source, folder / "source.mp4")
        for name, pixel in (("rgb", "gbrp16le"), ("alpha", "gray16le")):
            await asyncio.to_thread(self.ffmpeg, "-i", str(source), "-vf", "format=" + pixel,
                "-threads", "1", "-an", "-c:v", "ffv1", str(folder / f"{name}.mkv"))
        await asyncio.to_thread(self.ffmpeg, "-f", "lavfi", "-i", "color=red:s=32x32:r=10:d=0.3",
            "-vf", "format=yuva420p", "-threads", "1", "-c:v", "ffv1", "-f", "matroska", str(folder / "person.webm"))
        shared = {"handoff_id": handoff, "country": "墨西哥", "keyword": "fixture keyword", "context_id": context_id,
            "source_document": "fixture.xlsx", "source_row": 3, "video_id": video_id,
            "video_url": f"https://www.tiktok.com/@fixture/video/{video_id}", "source_sha256": digest,
            "reference_images": [{"path": str(reference), "sha256": file_hash(reference)}],
            "authorization": {"source_type": "creator_original", "authorization_reference": "fixture-creator",
                              "watermark_attestation": "creator_original_clean"}, "screening": {"decision": "accepted"}}
        self.entry = {**shared, "source_video": str(source)}
        self.write_inbox()
        rgba_sha = file_hash(folder / "person.webm")
        self.packet = {**shared, "schema": "videofusion.person-approved.v1", "status": "READY",
            "source_video": "source.mp4", "person_rgb_video": "rgb.mkv", "person_alpha_video": "alpha.mkv",
            "person_rgba_video": "person.webm", "person_rgb_sha256": file_hash(folder / "rgb.mkv"),
            "person_alpha_sha256": file_hash(folder / "alpha.mkv"), "person_rgba_sha256": rgba_sha,
            "video_fusion_job_id": job_id, "video_fusion_review": {"confirmed_person_review": True,
                "reviewed_at": 1, "handoff_id": handoff, "source_sha256": digest,
                "video_fusion_job_id": job_id, "result_sha256": rgba_sha}}
        self.write_packet()

    def ffmpeg(self, *args):
        subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-filter_threads", "1", *args],
            check=True, capture_output=True)

    def write_inbox(self, path=None):
        (path or self.inbox).write_text(json.dumps({"schema": "tiktok-auto.videofusion-inbox.v1",
            "downloads_dir": str(self.downloads), "entries": [self.entry]}), encoding="utf-8")

    def write_packet(self):
        self.path.write_text(json.dumps(self.packet), encoding="utf-8")

    def make_automatic_packet(self):
        """Turn the fixture into Studio's alpha-gated non-human receipt."""
        source_entry = {**self.entry}
        source_entry_sha256 = hashlib.sha256(json.dumps(
            source_entry, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        manifest = self.service.settings.storage_root / "videofusion-reviewed-sources.json"
        manifest.write_text(json.dumps({"schema": "factory.videofusion-reviewed-sources.v1", "entries": [source_entry]},
                                       ensure_ascii=False), encoding="utf-8")
        packet = {**self.packet, "schema": "videofusion.person-automatic.v1",
                  "source_handoff_id": self.packet["handoff_id"], "decision_type": "AUTOMATIC_EXPORT_POLICY",
                  "policy_id": "jianying-fine-export-v1", "human_review": "NOT_REQUIRED",
                  "source_entry_sha256": source_entry_sha256}
        packet["approval_version_id"] = _approval_version_id(packet)
        quality = {"schema": "videofusion.alpha-quality-gate.v1", "status": "passed", "passed": True,
                   "frames": 3, "transparent_frames": 1, "opaque_frames": 2,
                   "mean_foreground_coverage": 0.5, "source_sha256": packet["source_sha256"],
                   "result_sha256": packet["person_rgba_sha256"], "person_rgba_sha256": packet["person_rgba_sha256"]}
        packet["alpha_quality"] = quality
        packet["video_fusion_review"] = {
            "schema": "videofusion.person-automatic-review.v1", "status": "READY",
            "decision_type": "AUTOMATIC_EXPORT_POLICY",
            "policy_id": "jianying-fine-export-v1", "human_review": "NOT_REQUIRED",
            "handoff_status": "EXPORTED", "handoff_id": packet["handoff_id"],
            "source_handoff_id": packet["handoff_id"], "approval_version_id": packet["approval_version_id"],
            "source_sha256": packet["source_sha256"], "result_sha256": packet["person_rgba_sha256"],
            "person_rgba_sha256": packet["person_rgba_sha256"], "source_entry_sha256": source_entry_sha256,
            "video_fusion_job_id": packet["video_fusion_job_id"], "alpha_quality": quality,
        }
        self.packet = packet
        self.path = self.path.parent.parent / packet["approval_version_id"] / "videofusion_approval.json"
        self.path.parent.mkdir()
        for name in ("source.mp4", "rgb.mkv", "alpha.mkv", "person.webm"):
            shutil.copyfile(self.path.parent.parent / self.packet["handoff_id"] / name, self.path.parent / name)
        self.write_packet()

    async def test_new_source_imports_once_and_reaches_real_serial_queue_without_dispatch(self):
        first = await self.service.import_packet(self.path)
        second = await self.service.import_packet(self.path)
        self.assertEqual(first["decision"], second["decision"])
        state = self.repository.state()
        self.assertEqual(len(state["tasks"]), 1)
        self.assertEqual(len(state["products"]), 1)
        self.assertEqual(len(state["collection_identities"]), 1)
        task = state["tasks"][0]
        self.assertEqual(task["collector_result"]["decision"], "accepted")
        self.assertIsNone(task["collector_result"]["legacy_vidbee_task_id"])
        source = next(row for row in state["assets"] if row["type"] == "source")
        self.assertEqual(file_hash(source["storage_path"]), self.packet["source_sha256"])
        self.assertEqual(source["probe_metadata"]["frame_count"], 3)
        self.assertTrue(Path(source["storage_path"]).is_relative_to(self.service.settings.storage_root.resolve()))
        self.assertEqual(task["context"]["production"]["videofusion_policy"]["person_asset_id"], first["asset_id"])
        self.assertEqual(task["context"]["person_serial_queues"][0]["items"][0]["manual_review_id"], first["review_id"])
        self.assertEqual([run["provider"] for run in state["runs"]], ["VideoFusionSourceAdmission", "VideoFusionPersonImport"])
        self.assertEqual([row["status"] for row in state["reviews"]], ["approved"])
        person = next(row for row in state["assets"] if row["id"] == first["asset_id"])
        reference = person["legacy_reference"]
        self.assertEqual(person["sha256"], self.packet["person_rgb_sha256"])
        self.assertEqual(reference["alpha_sha256"], self.packet["person_alpha_sha256"])
        recipe = json.loads(Path(reference["manifest_path"]).with_name("import_recipe.json").read_text())
        self.assertTrue(recipe["videofusion_exported_tracks_reused"])
        self.assertEqual(len(recipe["commands"]), 2)

    async def test_alpha_passed_automatic_packet_queues_without_human_review_or_fee_permit(self):
        self.make_automatic_packet()
        first = await self.service.import_packet(self.path)
        second = await self.service.import_packet(self.path)
        self.assertEqual(first["decision"], second["decision"])
        self.assertEqual(first["status"], "QUEUED")
        self.assertIsNone(first["review_id"])
        state = self.repository.state()
        task = state["tasks"][0]
        person = next(row for row in state["assets"] if row["id"] == first["asset_id"])
        policy = task["context"]["production"]["videofusion_policy"]
        self.assertEqual(policy["schema"], "factory.videofusion-policy.v2")
        self.assertEqual(policy["approval_version_id"], self.packet["approval_version_id"])
        self.assertEqual(task["context"]["production"]["automatic_production_authorized"]["stages"], ["prompt", "background"])
        reviews = [row for row in state["reviews"] if row.get("asset_id") == person["id"]]
        self.assertEqual([(row["status"], row["issues"]) for row in reviews],
                         [("superseded", ["AUTOMATIC_ALPHA_RECEIPT"])])
        queue = task["context"]["person_serial_queues"][0]
        self.assertEqual(queue["items"][0]["automatic_videofusion_receipt_id"], self.packet["approval_version_id"])
        self.assertTrue(any(row["action"] == "videofusion.person_auto_imported" for row in state["audits"]))
        self.assertFalse((self.service.settings.storage_root / "external_budget").exists())
        # The automatic receipt is sufficient to recover the exact registered
        # person.  The live Jianying-only route must not ask the retired
        # Factory/Comfy cutout provider for an implementation fingerprint.
        self.assertEqual(self.production._asset(task["id"], "person", state=state)["id"], person["id"])

    async def test_automatic_packet_rejects_nested_review_not_ready(self):
        self.make_automatic_packet()
        self.packet["video_fusion_review"]["status"] = "EXPORT_PENDING"
        self.write_packet()
        with self.assertRaisesRegex(HTTPException, "VIDEO_FUSION_AUTOMATIC_RECEIPT_INVALID"):
            await self.service.import_packet(self.path)

    async def test_automatic_packet_has_scoped_external_intent_not_generic_budget_bypass(self):
        self.make_automatic_packet()
        result = await self.service.import_packet(self.path)
        task_id, asset_id = result["task_id"], result["asset_id"]
        authorization = self.production._external_authorization(task_id, "prompt")
        self.assertTrue(authorization["ready"])
        self.assertTrue(authorization["automatic_videofusion"])
        self.assertEqual(authorization["authorization_id"], self.packet["approval_version_id"])
        self.assertEqual(authorization["policy_id"], "jianying-fine-export-v1")
        self.assertFalse((self.service.settings.storage_root / "external_budget").exists())

        context = {"external_budget_required": False,
                   "automatic_videofusion_authorization": authorization}
        def reserve(state):
            task = next(row for row in state["tasks"] if row["id"] == task_id)
            return self.production._reserve_automatic_external_request(
                state, task, "prompt", "run-auto-intent", None, context)
        claim = self.repository.mutate(reserve)
        self.assertEqual(claim["status"], "RESERVED")
        self.assertEqual(claim["person_asset_id"], asset_id)

        def finish(state):
            self.production._finish_automatic_external_request(
                state, task_id, "prompt", "run-auto-intent", None, context, {"status": "READY"})
        self.repository.mutate(finish)
        state = self.repository.state()
        saved = state["tasks"][0]["context"]["production"]["automatic_external_requests"]
        self.assertEqual([row["status"] for row in saved], ["COMPLETED"])
        with self.assertRaisesRegex(HTTPException, "UNKNOWN_EXTERNAL_REQUEST"):
            self.repository.mutate(reserve)
        self.assertTrue(any(row["action"] == "production.automatic_external_reserved" for row in state["audits"]))

    async def test_untrusted_metadata_and_changed_refs_do_not_register_any_task(self):
        self.packet["keyword"] = "wrong keyword"
        self.write_packet()
        with self.assertRaisesRegex(HTTPException, "VIDEO_FUSION_TIKTOK_INBOX_EVIDENCE_INVALID"):
            await self.service.import_packet(self.path)
        self.packet["keyword"] = self.entry["keyword"]
        self.write_packet()
        Path(self.entry["reference_images"][0]["path"]).write_bytes(b"wrong bytes")
        with self.assertRaisesRegex(HTTPException, "VIDEO_FUSION_LOCAL_MEDIA_VERIFICATION_FAILED"):
            await self.service.import_packet(self.path)
        self.assertFalse(self.repository.state()["tasks"])

    async def test_local_lossless_track_uses_separate_cap_from_external_upload(self):
        folder = self.path.parent
        largest_compressed = max((folder / self.packet[key]).stat().st_size
                                 for key in ("source_video", "person_rgba_video"))
        rgb = folder / self.packet["person_rgb_video"]
        rgb.unlink()
        await asyncio.to_thread(self.ffmpeg, "-f", "lavfi", "-i", "testsrc2=s=32x32:r=10:d=0.3",
            "-vf", "format=gbrp16le", "-threads", "1", "-an", "-c:v", "ffv1", str(rgb))
        self.assertGreater(rgb.stat().st_size, largest_compressed)
        self.service.settings.manual_import_max_bytes = largest_compressed
        self.packet["person_rgb_sha256"] = file_hash(rgb)
        self.write_packet()
        receipt = await self.service.import_packet(self.path)
        self.assertEqual(self.repository.read_asset(receipt["asset_id"])["sha256"], file_hash(rgb))

        self.service.settings.manual_import_max_bytes = 1
        with self.assertRaises(HTTPException) as raised:
            self.service._read_packet(self.path)
        self.assertEqual(raised.exception.status_code, 413)

    def configure_production_permit(self):
        self.service.settings.integration_dry_run = False
        path = self.root / PERMIT_FILE
        permit = {field: self.packet[field] for field in IDENTITY_FIELDS}
        permit.update(schema=PERMIT_SCHEMA, previous_authorization_id="auth-existing", previous_task_id="tsk-existing",
                      limit_policy=LIMIT_POLICY, limits={"prompt": None, "background": None})
        path.write_text(json.dumps(permit), encoding="utf-8")
        path.chmod(0o600)
        return path

    async def test_confirmed_packet_consumes_permit_and_authorizes_only_its_task_and_production(self):
        permit = self.configure_production_permit()
        self.packet["video_fusion_review"]["confirmed_person_review"] = False
        self.write_packet()
        with self.assertRaisesRegex(HTTPException, "VIDEO_FUSION_REVIEW_RECEIPT_INVALID"):
            await self.service.import_packet(self.path)
        self.assertTrue(permit.is_file())
        self.assertFalse((self.service.settings.storage_root / "external_budget").exists())

        self.packet["video_fusion_review"]["confirmed_person_review"] = True
        self.write_packet()
        imported = await self.service.import_packet(self.path)
        self.assertFalse(permit.exists())
        self.assertTrue(permit.with_suffix(".applied.json").is_file())
        for family in ("prompt", "background"):
            self.assertTrue(authorization_status(self.service.settings.storage_root, family, imported["task_id"])["ready"])
            self.assertFalse(authorization_status(self.service.settings.storage_root, family, "tsk-other")["ready"])
        self.assertFalse(authorization_status(self.service.settings.storage_root, "vision", imported["task_id"])["ready"])
        active = self.service.settings.storage_root / "external_budget" / "active.json"
        before = active.read_bytes()
        await self.service.import_packet(self.path)
        self.assertEqual(active.read_bytes(), before)

    async def test_permit_preserves_existing_finite_authorization_and_ledger(self):
        permit = self.configure_production_permit()
        directory = self.service.settings.storage_root / "external_budget"
        directory.mkdir()
        active = directory / "active.json"
        active.write_text(json.dumps({"status": "APPROVED", "id": "auth-existing", "scope": PRODUCTION_SCOPE,
            "limit_policy": LIMIT_POLICY, "task_ids": ["tsk-existing"], "limits": {"prompt": 2, "background": None}}))
        ledger = directory / "auth-existing.json"
        ledger.write_text(json.dumps({"authorization_id": "auth-existing", "requests": [{"family": "prompt", "request_key": "tsk-existing:one"}]}))
        before = active.read_bytes(), ledger.read_bytes()
        imported = await self.service.import_packet(self.path)
        self.assertTrue(permit.is_file())
        self.assertEqual((active.read_bytes(), ledger.read_bytes()), before)
        self.assertFalse(authorization_status(self.service.settings.storage_root, "prompt", imported["task_id"])["ready"])

    async def test_operator_adoption_preserves_source_provenance_and_requires_person_review(self):
        screening = {"decision": "operator_adopted", "prior_decision": "manual_review", "prior_reason": "analysis_error"}
        authorization = {"source_type": "operator_selected_local", "authorization_reference": "fixture-operator",
                         "watermark_attestation": "not_independently_verified"}
        for row in (self.entry, self.packet):
            row.update(screening=screening, authorization=authorization)
        self.write_inbox()
        self.write_packet()
        with self.assertRaisesRegex(HTTPException, "VIDEO_FUSION_OPERATOR_SOURCE_EVIDENCE_INVALID"):
            await self.service.import_packet(self.path)
        self.write_inbox(self.operator_sources)
        self.packet["video_fusion_review"]["confirmed_person_review"] = False
        self.write_packet()
        with self.assertRaisesRegex(HTTPException, "VIDEO_FUSION_REVIEW_RECEIPT_INVALID"):
            await self.service.import_packet(self.path)
        self.assertFalse(self.repository.state()["tasks"])

        self.packet["video_fusion_review"]["confirmed_person_review"] = True
        self.write_packet()
        receipt = await self.service.import_packet(self.path)
        state = self.repository.state()
        task = state["tasks"][0]
        proof = task["context"]["videofusion_source_admission"]
        self.assertEqual(task["collector_result"]["decision"], "operator_adopted")
        self.assertEqual(proof["screening"], screening)
        self.assertEqual(proof["authorization"], authorization)
        self.assertEqual(proof["inbox_sha256"], file_hash(self.operator_sources))
        self.assertEqual({row["name"]: row["status"] for row in state["stages"] if row["name"] in {"collector", "analysis"}},
                         {"collector": "skipped", "analysis": "skipped"})
        self.assertEqual(task["context"]["person_serial_queues"][0]["items"][0]["manual_review_id"], receipt["review_id"])
        self.production.collector = SimpleNamespace(context=lambda _: task["context"]["task_context"])
        source, saved = await self.production._saved_context(task)
        self.assertEqual(source["source_system"], "VideoFusionStudio")
        self.assertEqual(saved["video_id"], self.packet["video_id"])

    async def test_native_person_approval_joins_existing_watermark_reviewed_task_once(self):
        _, source_packet = self.service._read_packet(self.path)
        task, source = self.service.admission.resolve(source_packet)
        source_review_id = "review-fixture-watermark"
        context = task["context"]["task_context"]
        result = {**task["collector_result"], "decision": "manual_review", "decision_reason": "watermark_unverified"}
        content = Path(source["storage_path"])
        evidence = {"scope": "SOURCE_WATERMARK_ONLY", "task_context": context, "source_asset_id": source["id"],
                    "source_video_id": task["source_video_id"], "source_sha256": source["sha256"],
                    "source_path": str(content), "source_size": source["size"], "source_mtime_ns": content.stat().st_mtime_ns,
                    "full_decode_verified": True, "legacy_video_id": context["video_id"], "legacy_video_url": context["video_url"],
                    "production_rules_sha256": "fixture-rules", "collector_result_sha256": fingerprint(result),
                    "product_image_hashes": [{"path": path, "sha256": file_hash(path)} for path in context["product_images"]]}
        approval = {"review_id": source_review_id, "asset_id": source["id"], "status": "approved",
                    "operator": "review_ui_confirmation", "confirmed_full_video_watermark_free": True,
                    "evidence": evidence, "fingerprint": fingerprint(evidence)}

        def record_source_review(state):
            current = state["tasks"][0]
            current.update(status="WAITING_REVIEW", collector_result=result)
            current["context"].update(production_rules={"sha256": "fixture-rules"}, source_watermark_reviews=[approval])
            current["context"][KEY] = {"origin": "WATERMARK", "queue_id": "queue-fixture-native", "provider": PROVIDER,
                "task_id": task["id"], "source_asset_id": source["id"], "source_sha256": source["sha256"],
                "review_id": source_review_id, "status": "DISPATCHED", "native_status": "approved",
                "handoff_id": self.packet["handoff_id"], "native_queue_entry_id": "d" * 32,
                "job_id": self.packet["video_fusion_job_id"]}
            state["reviews"].append({"id": source_review_id, "task_id": task["id"], "asset_id": source["id"],
                "status": "approved", "issues": ["WATERMARK_UNVERIFIED"], "note": "fixture source review"})

        self.repository.mutate(record_source_review)
        self.inbox.unlink()  # This result must use the existing Factory approval, without the collector inbox.
        self.packet.update(authorization={"source_type": "factory_watermark_review",
            "authorization_reference": source_review_id, "watermark_attestation": "human_full_video_watermark_free",
            "source_asset_id": source["id"], "task_id": task["id"], "review_fingerprint": "0" * 64},
            screening={"decision": "manual_review", "decision_reason": "watermark_unverified"},
            reference_images=evidence["product_image_hashes"])
        self.write_packet()
        with self.assertRaisesRegex(HTTPException, "VIDEO_FUSION_WATERMARK_REVIEW_CHANGED"):
            await self.service.import_packet(self.path)
        self.packet["authorization"]["review_fingerprint"] = approval["fingerprint"]
        self.packet["video_fusion_review"]["confirmed_person_review"] = False
        self.write_packet()
        with self.assertRaisesRegex(HTTPException, "VIDEO_FUSION_REVIEW_RECEIPT_INVALID"):
            await self.service.import_packet(self.path)
        self.assertEqual([asset["id"] for asset in self.repository.state()["assets"]], [source["id"]])

        self.packet["video_fusion_review"]["confirmed_person_review"] = True
        self.write_packet()
        receipt = await self.service.import_packet(self.path)
        self.assertEqual(receipt, await self.service.import_packet(self.path))
        state = self.repository.state()
        self.assertEqual([row["id"] for row in state["tasks"]], [task["id"]])
        saved = state["tasks"][0]
        self.assertEqual(saved["collector_result"], result)
        self.assertEqual(saved["context"]["source_watermark_reviews"], [approval])
        items = saved["context"]["person_serial_queues"][0]["items"]
        self.assertEqual([(item["source_asset_id"], item["person_asset_id"], item["manual_review_id"]) for item in items],
                         [(source["id"], receipt["asset_id"], receipt["review_id"])])
        self.assertEqual([row["status"] for row in state["reviews"]], ["approved", "approved"])

    async def test_asset_adoption_preserves_old_collection_and_joins_exact_person_queue(self):
        _, source_packet = self.service._read_packet(self.path)
        task, source = self.service.admission.resolve(source_packet)
        context = task["context"]["task_context"]
        collection = {**task["collector_result"], "decision": "manual_review", "decision_reason": "watermark_unverified"}
        triage = {"decision": "QUARANTINED", "reason": "watermark_unverified"}
        source_review_id = "review-fixture-unconfirmed-watermark"
        pending = {"review_id": source_review_id, "asset_id": source["id"], "status": "pending"}
        marker = {key: self.packet[key] for key in ("context_id", "video_id", "handoff_id", "source_sha256")}
        marker.update(
            authorization={"source_type": "factory_operator_adoption", "authorization_reference": "adoption-fixture",
                           "watermark_attestation": "not_independently_verified", "task_id": task["id"], "source_asset_id": source["id"]},
            screening={"decision": "operator_adopted", "decision_reason": "asset_workflow_manual_start"},
            reference_images=[{"path": path, "sha256": file_hash(path)} for path in context["product_images"]],
        )
        marker["authorization"]["adoption_fingerprint"] = factory_operator_adoption_fingerprint(marker)
        self.packet.update(copy.deepcopy(marker))
        self.inbox.unlink()
        self.write_packet()
        with self.assertRaisesRegex(HTTPException, "VIDEO_FUSION_FACTORY_OPERATOR_ADOPTION_CHANGED"):
            await self.service.import_packet(self.path)

        def record_admission(state):
            existing = state["tasks"][0]
            existing.update(status="COLLECTED", collector_result=collection)
            existing["context"].update(collector_auto_triage=triage, source_watermark_reviews=[pending],
                                       **{FACTORY_OPERATOR_ADOPTION_KEY: marker})
            state["assets"][0].update(source_system="TikTok_Auto", status="rejected")
            state["reviews"].append({"id": source_review_id, "task_id": task["id"], "asset_id": source["id"],
                "status": "pending", "issues": ["WATERMARK_UNVERIFIED"], "note": "未独立核验水印"})

        self.repository.mutate(record_admission)
        self.packet["authorization"]["source_asset_id"] = "ast-other"
        self.write_packet()
        with self.assertRaisesRegex(HTTPException, "VIDEO_FUSION_FACTORY_OPERATOR_ADOPTION_CHANGED"):
            await self.service.import_packet(self.path)
        self.packet["authorization"]["source_asset_id"] = source["id"]
        self.packet["video_fusion_review"]["confirmed_person_review"] = False
        self.write_packet()
        with self.assertRaisesRegex(HTTPException, "VIDEO_FUSION_REVIEW_RECEIPT_INVALID"):
            await self.service.import_packet(self.path)
        self.assertEqual([asset["id"] for asset in self.repository.state()["assets"]], [source["id"]])

        self.packet["video_fusion_review"]["confirmed_person_review"] = True
        self.write_packet()
        receipt = await self.service.import_packet(self.path)
        self.assertEqual(receipt, await self.service.import_packet(self.path))
        state = self.repository.state()
        self.assertEqual([row["id"] for row in state["tasks"]], [task["id"]])
        saved = state["tasks"][0]
        self.assertEqual(saved["collector_result"], collection)
        self.assertEqual(saved["context"]["collector_auto_triage"], triage)
        self.assertEqual(saved["context"]["source_watermark_reviews"], [pending])
        self.assertEqual(self.repository.read_asset(source["id"])["status"], "rejected")
        self.assertEqual({row["id"]: row["status"] for row in state["reviews"]},
                         {source_review_id: "pending", receipt["review_id"]: "approved"})
        items = saved["context"]["person_serial_queues"][0]["items"]
        self.assertEqual([(item["source_asset_id"], item["person_asset_id"], item["manual_review_id"]) for item in items],
                         [(source["id"], receipt["asset_id"], receipt["review_id"])])
        person = next(asset for asset in state["assets"] if asset["id"] == receipt["asset_id"])
        path, _ = self.production.registry.content(person["id"])
        self.production.registry._person_pair(saved, person, path, person["probe_metadata"], person["sha256"], verified_asset=person)
        self.production._serial_guard(state, [task["id"]], verify_media=False)
        self.production.collector = SimpleNamespace(context=lambda _: context)
        bound_source, saved_context = await self.production._saved_context(saved)
        self.assertEqual(bound_source["id"], source["id"])
        self.assertEqual(saved_context["source_video"], source["storage_path"])

    async def test_hidden_staging_and_wrong_review_job_are_refused(self):
        temporary = self.path.parent.parent / ("." + self.path.parent.name + ".part")
        shutil.copytree(self.path.parent, temporary)
        with self.assertRaisesRegex(HTTPException, "VIDEO_FUSION_PACKET_ROOT_INVALID"):
            await self.service.import_packet(temporary / self.path.name)
        self.packet["video_fusion_review"]["video_fusion_job_id"] = "f" * 32
        self.write_packet()
        with self.assertRaisesRegex(HTTPException, "VIDEO_FUSION_REVIEW_RECEIPT_INVALID"):
            await self.service.import_packet(self.path)
        self.assertFalse(self.repository.state()["tasks"])

    async def test_existing_exact_task_does_not_duplicate_and_paused_task_stays_paused(self):
        _, packet = self.service._read_packet(self.path)
        task, source = self.service.admission.resolve(packet)
        self.assertEqual(self.service.admission.resolve(packet)[0]["id"], task["id"])
        self.repository.mutate(lambda state: state["tasks"][0].update(status="PAUSED"))
        with self.assertRaisesRegex(HTTPException, "VIDEO_FUSION_TASK_NOT_READY"):
            await self.service.import_packet(self.path)
        state = self.repository.state()
        self.assertEqual(state["tasks"][0]["status"], "PAUSED")
        self.assertEqual([row["id"] for row in state["assets"]], [source["id"]])
        self.assertFalse(state["reviews"])

    async def test_admitted_source_cannot_be_rebound_to_another_packet_before_queue(self):
        _, packet = self.service._read_packet(self.path)
        self.service.admission.resolve(packet)
        self.packet["video_fusion_review"]["reviewed_at"] = 2
        self.write_packet()
        with self.assertRaisesRegex(HTTPException, "VIDEO_FUSION_HANDOFF_PACKET_CHANGED"):
            await self.service.import_packet(self.path)
        self.assertEqual(len(self.repository.state()["tasks"]), 1)
        self.assertFalse(self.repository.state()["reviews"])

    async def test_canonical_video_with_changed_source_does_not_create_duplicate(self):
        _, packet = self.service._read_packet(self.path)
        self.service.admission.resolve(packet)
        packet["source_sha256"] = "f" * 64
        with self.assertRaisesRegex(HTTPException, "VIDEO_FUSION_CANONICAL_SOURCE_CONFLICT"):
            self.service.admission.resolve(packet)
        self.assertEqual(len(self.repository.state()["tasks"]), 1)


if __name__ == "__main__":
    unittest.main()
