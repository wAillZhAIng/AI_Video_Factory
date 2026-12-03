import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx

from app.integrations.videofusion_source_queue import (
    ENGINE, KEY, MANIFEST_SCHEMA, PROVIDER, VideoFusionSourceQueue,
)
from app.integrations.source_review import fingerprint


class Repository:
    def __init__(self):
        self.data = {key: [] for key in ("tasks", "assets", "runs", "reviews", "audits", "batches")}
        self.data["settings"] = {"production_policy": {"auto_advance": True}}

    def state(self):
        return copy.deepcopy(self.data)

    def mutate(self, change):
        snapshot = self.state()
        result = change(snapshot)
        self.data = snapshot
        return result

    def read_task(self, task_id):
        return next((task for task in self.state()["tasks"] if task["id"] == task_id), None)


class VideoFusionSourceQueueTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.storage = Path(directory.name).resolve()
        self.repository = Repository()
        self.production = SimpleNamespace(repository=self.repository, settings=SimpleNamespace(
            storage_root=self.storage, integration_dry_run=False, production_recovery_enabled=True), _history_guard=Mock())
        self.runtime = SimpleNamespace(port=8865)
        self.intake = VideoFusionSourceQueue(self.production, self.runtime)
        self.tasks = [self._fixture(index) for index in (1, 2)]
        self.native_queue, self.posts = [], []
        self.lose_reply = False
        self.engine = ENGINE
        self.mode = "jianying-fine"
        self.backend_ready = True
        self.backend_safe = False
        self.backend_sha = None
        self.execution_ready = True
        self.review_required = False
        self.automatic_handoff = True
        self.profile_sha = None
        self.parity_status = "unverified"
        self.parity_override = None
        self.engine_sha = None
        self.engine_implementation = "server.jianying_ui_matting.run_jianying_fine_ui"
        self.backend_implementation = self.engine_implementation
        self.backend_engine = ENGINE
        self.cutout_only = True
        self.backend_independent = True
        self.fallback_backend = None
        self.data_root_override = None
        self.capability_receipt = {
            "export_profile": {"verified": True, "ultra_clear": True,
                               "resolution": "1080P", "frame_rate": "60"},
            "alpha": {"verified": True, "source": "jianying_pixel_mask"},
        }
        self.backend_capability_receipt = None

    def _fixture(self, number):
        task_id, asset_id, review_id, run_id = (prefix + str(number) for prefix in ("task-", "asset-", "review-", "run-"))
        original, image = f"unit source {number}".encode(), self.storage / "reference.png"
        source_digest = hashlib.sha256(original).hexdigest()
        source = self.storage / "projects" / "proj-local" / "tasks" / task_id / "source" / source_digest / "Original.mp4"
        source.parent.mkdir(parents=True)
        source.write_bytes(original)
        image.write_bytes(b"unit reference")
        context = {"task_id": task_id, "context_id": "a" * 16, "video_id": str(number), "country": "MX", "keyword": "fixture",
                   "video_url": f"https://www.tiktok.com/@fixture/video/{number}", "source_document": "manual", "source_row": 0,
                   "product_images": [str(image)]}
        result = {"decision_reason": "watermark_unverified", "download_status": "completed"}
        evidence = {"scope": "SOURCE_WATERMARK_ONLY", "task_context": context, "source_asset_id": asset_id,
                    "source_video_id": "source-video-" + task_id, "source_sha256": source_digest,
                    "source_path": str(source), "source_size": source.stat().st_size, "source_mtime_ns": source.stat().st_mtime_ns,
                    "full_decode_verified": True, "legacy_video_id": context["video_id"], "legacy_video_url": context["video_url"],
                    "production_rules_sha256": "rules", "collector_result_sha256": fingerprint(result),
                    "product_image_hashes": [{"path": str(image), "sha256": hashlib.sha256(image.read_bytes()).hexdigest()}]}
        proof = self.storage / f"proof{number}.json"
        proof.write_text(json.dumps({"run_id": run_id, "evidence": evidence, "search_count": 0, "download_submission_count": 0,
                                     "paid_requests": 0, "result": {"status": "READY", "asset": {"path": str(source), "sha256": source_digest}}}))
        approval = {"review_id": review_id, "asset_id": asset_id, "status": "approved", "operator": "review_ui_confirmation",
                    "evidence": evidence, "fingerprint": fingerprint(evidence), "confirmed_full_video_watermark_free": True,
                    "verification": {"path": str(proof), "sha256": hashlib.sha256(proof.read_bytes()).hexdigest(),
                                     "verification_run_id": run_id}}
        task = {"id": task_id, "project_id": "proj-local", "status": "COLLECTED", "execution_mode": "integration", "source_video_id": evidence["source_video_id"],
                "collector_result": result, "context": {"task_context": context, "production_rules": {"sha256": "rules"},
                                                         "source_watermark_reviews": [approval]}}
        self.repository.data["tasks"].append(task)
        self.repository.data["assets"].append({"id": asset_id, "task_id": task_id, "type": "source", "registry_status": "registered",
            "status": "downloaded", "legacy_video_id": context["video_id"], "legacy_context_id": context["context_id"],
            "storage_path": str(source), "size": source.stat().st_size, "sha256": source_digest,
            "source_url": context["video_url"], "probe_metadata": {"full_decode_verified": True}})
        self.repository.data["runs"].append({"id": run_id, "task_id": task_id, "stage": "download", "status": "success"})
        self.repository.data["reviews"].append({"id": review_id, "task_id": task_id, "asset_id": asset_id, "status": "approved",
                                                  "issues": ["WATERMARK_UNVERIFIED"]})
        return (task_id, asset_id, review_id)

    def _record(self, number, *, legacy=False):
        task_id, asset_id, review_id = self.tasks[number]
        receipt = self.repository.mutate(lambda state: self.intake.record_source_approval(
            state, next(task for task in state["tasks"] if task["id"] == task_id), asset_id, review_id))
        if legacy:
            self.repository.data["tasks"][number]["context"][KEY]["provider"] = "local"
        return receipt

    def _surface(self, request):
        path = request.url.path
        if path == "/api/health":
            parity = self.parity_override or self.parity_status
            return httpx.Response(200, json={"data_root": self.data_root_override or str(self.intake._native_data_root()),
                "cutout_only": self.cutout_only, "engine": {
                "id": self.engine, "sha256": self.engine_sha, "implementation": self.engine_implementation,
                "automatic_matting_mode": self.mode,
                "ready": self.backend_ready, "execution_ready": self.execution_ready,
                "review_required": self.review_required, "production_safe": self.backend_safe,
                "automatic_handoff_after_alpha_quality_gate": self.automatic_handoff,
                "capability_receipt": self.capability_receipt,
                "fallback_backend": self.fallback_backend,
                "backend": {"id": self.backend_engine, "implementation": self.backend_implementation,
                            "ready": self.backend_ready,
                            "production_safe": self.backend_safe, "model_sha256": self.backend_sha,
                            "execution_ready": self.execution_ready, "review_required": self.review_required,
                            "automatic_handoff_after_alpha_quality_gate": self.automatic_handoff,
                            "canonical_profile_sha256": self.profile_sha, "fine_status": "unverified",
                            "independent": self.backend_independent,
                            "parity_status": parity, "fallback_allowed": False,
                            "capability_receipt": (self.backend_capability_receipt
                                                   if self.backend_capability_receipt is not None
                                                   else self.capability_receipt)}}})
        if path == "/api/handoff":
            entries = json.loads(self.intake.manifest.read_bytes())["entries"]
            return httpx.Response(200, json={"media": [entry | {"id": entry["video_id"] * 32} for entry in entries]})
        if path == "/api/matting-queue":
            return httpx.Response(200, json={"entries": self.native_queue})
        self.assertEqual((request.method, path), ("POST", "/api/matting"))
        payload = json.loads(request.content)
        self.posts.append(payload)
        native = {"id": "a" * 32, "job_id": "b" * 32, "status": "queued", "media_id": payload["id"],
                  "handoff_id": payload["handoff_id"], "options": {"mode": "jianying-fine"}}
        self.native_queue.append(native)
        if self.lose_reply:
            self.lose_reply = False
            raise httpx.ReadTimeout("lost after acceptance", request=request)
        return httpx.Response(200, json={"job_id": native["job_id"], "queue_entry_id": native["id"]})

    def _attach_transport(self):
        self.intake._client = lambda: httpx.AsyncClient(base_url=self.intake.origin, transport=httpx.MockTransport(self._surface))

    async def test_asset_button_creates_one_intent_dispatches_and_waits_for_automatic_handoff(self):
        task_id, asset_id, _ = self.tasks[0]
        self.repository.data["runs"].append({"id": "old-cutout", "task_id": task_id,
                                             "stage": "cutout", "status": "failed"})
        first = await self.intake.start_from_asset(asset_id)
        repeated = await self.intake.start_from_asset(asset_id)
        self.assertEqual((first["accepted"], first["status"], first["route"]), (True, "QUEUED", "/cutout"))
        self.assertEqual(first["queue_entry"], repeated["queue_entry"])
        self.assertEqual(first["queue_entry"]["origin"], "ASSET_OPERATOR")
        self.assertTrue(first["queue_entry"]["adoption_id"].startswith("adoption-"))
        self._attach_transport()
        await self.intake._advance()
        self.native_queue[0]["status"] = "handoff_pending"
        self.native_queue[0]["export_profile_verified"] = True
        await self.intake._advance()
        handoff = await self.intake.start_from_asset(asset_id)
        self.assertEqual((handoff["accepted"], handoff["status"], handoff["route"]),
                         (True, "HANDOFF_PENDING", "/cutout"))
        self.assertEqual(self.intake.get(task_id)["native_status"], "handoff_pending")
        self.assertEqual(len(self.posts), 1)

    def test_native_data_root_is_always_the_embedded_runtime_cutout_directory(self):
        canonical_studio = self.storage.parent / "canonical-studio"
        inherited = self.storage.parent / "old-videofusion-native"
        with patch("app.integrations.videofusion_source_queue.STUDIO_ROOT", canonical_studio), patch.dict(
                "os.environ", {"VIDEOSTUDIO_DATA_DIR": str(inherited)}):
            self.assertEqual(self.intake._native_data_root(), (canonical_studio / ".runtime" / "cutout").resolve())

    async def test_explicit_asset_retry_requeues_failed_native_job_by_same_handoff(self):
        task_id, asset_id, _ = self.tasks[0]
        original = self._record(0)
        self._attach_transport()
        await self.intake._advance()
        self.assertEqual(len(self.posts), 1)
        self.native_queue[0]["status"] = "failed"
        await self.intake._advance()
        failed = self.intake.get(task_id)
        self.assertEqual(failed["native_status"], "failed")

        retry = await self.intake.start_from_asset(asset_id)
        self.assertEqual((retry["accepted"], retry["status"], retry["route"]), (True, "QUEUED", "/cutout"))
        self.assertEqual(retry["queue_entry"]["queue_id"], original["queue_id"])
        self.assertTrue(retry["queue_entry"]["manual_retry_requested"])
        self.assertEqual(retry["queue_entry"]["operator_retry_attempts"], 1)
        self.assertEqual(retry["queue_entry"]["native_receipt_history"], [{
            "queue_entry_id": failed["native_queue_entry_id"], "job_id": failed["job_id"], "status": "failed"}])

        await self.intake._advance()
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(self.posts[0]["handoff_id"], self.posts[1]["handoff_id"])
        self.assertEqual(self.posts[0]["id"], self.posts[1]["id"])
        self.assertEqual(self.native_queue[0]["status"], "failed")
        self.assertEqual(self.native_queue[1]["status"], "queued")
        dispatched = self.intake.get(task_id)
        self.assertEqual(dispatched["native_status"], "queued")
        self.assertFalse(dispatched["manual_retry_requested"])
        await self.intake._advance()
        self.assertEqual(len(self.posts), 2)

    async def test_asset_button_reports_changed_approved_source_without_creating_intent(self):
        _, asset_id, _ = self.tasks[0]
        Path(self.repository.data["assets"][0]["storage_path"]).write_bytes(b"different original")
        result = await self.intake.start_from_asset(asset_id)
        self.assertEqual((result["accepted"], result["code"]), (False, "VIDEOFUSION_SOURCE_EVIDENCE_CHANGED"))
        self.assertNotIn(KEY, self.repository.data["tasks"][0]["context"])

    async def test_approved_legacy_entries_are_never_replayed_into_jianying(self):
        first = self._record(0, legacy=True)
        second = self._record(1, legacy=True)
        self._attach_transport()
        existing_runs = len(self.repository.data["runs"])
        await self.intake._advance()
        self.assertEqual(self.posts, [])
        self.assertEqual(self.intake.get(self.tasks[0][0])["queue_id"], first["queue_id"])
        self.assertEqual(self.intake.get(self.tasks[1][0])["queue_id"], second["queue_id"])
        self.assertEqual([task["context"][KEY]["provider"] for task in self.repository.data["tasks"]], ["local", "local"])
        self.assertEqual(len(self.repository.data["runs"]), existing_runs)
        manifest = json.loads(self.intake.manifest.read_bytes())
        self.assertEqual(manifest["schema"], MANIFEST_SCHEMA)
        self.assertEqual(manifest["entries"], [])

    async def test_stale_engine_receipt_without_native_job_is_canonicalized_once_then_dispatched(self):
        self._record(0)
        entry = self.repository.data["tasks"][0]["context"][KEY]
        entry.update({
            "status": "QUEUED",
            "native_status": "awaiting_review",
            "native_queue_entry_id": None,
            "job_id": None,
            "backend_execution": {"engine_id": "jianying-independent-gru", "mode": "local-ai"},
        })
        self._attach_transport()

        await self.intake._advance()

        self.assertEqual(len(self.posts), 1)
        receipt = self.intake.get(self.tasks[0][0])
        self.assertEqual(receipt["native_status"], "queued")
        self.assertEqual(receipt["backend_execution"]["engine_id"], ENGINE)
        self.assertEqual(receipt["backend_execution"]["matting_mode"], "jianying-fine")
        history = receipt["native_receipt_history"]
        self.assertEqual(history[-1]["engine_id"], "jianying-independent-gru")
        self.assertEqual(history[-1]["mode"], "local-ai")
        self.assertEqual(history[-1]["status"], "awaiting_review")
        self.assertEqual(self.repository.data["tasks"][0]["context"][KEY]["canonicalization"]["version"],
                         "jianying-fine-entry-canonicalization-v1")

        await self.intake._advance()
        self.assertEqual(len(self.posts), 1)

    async def test_stale_engine_with_active_native_row_never_resets_or_reposts(self):
        self._record(0)
        entry = self.repository.data["tasks"][0]["context"][KEY]
        entry.update({
            "status": "DISPATCHED",
            "native_status": "running",
            "native_queue_entry_id": "c" * 32,
            "job_id": "d" * 32,
            "backend_execution": {"engine_id": "jianying-independent-gru", "mode": "local-ai"},
        })
        staged = self.intake._stage()
        self.assertEqual(len(staged), 1)
        packet = staged[0][1]
        self.native_queue.append({
            "id": "c" * 32, "job_id": "d" * 32, "status": "running",
            "media_id": packet["video_id"] * 32, "handoff_id": packet["handoff_id"],
            "options": {"mode": "local-ai"},
        })
        self._attach_transport()

        await self.intake._advance()

        self.assertEqual(self.posts, [])
        receipt = self.intake.get(self.tasks[0][0])
        self.assertEqual(receipt["native_queue_entry_id"], "c" * 32)
        self.assertEqual(receipt["error_code"], "VIDEOFUSION_LEGACY_NATIVE_ACTIVE")

    async def test_historic_manual_status_is_blocked_not_treated_as_person_approval(self):
        self._record(0)
        entry = self.repository.data["tasks"][0]["context"][KEY]
        entry.update({
            "status": "DISPATCHED",
            "native_status": "approved",
            "native_queue_entry_id": "a" * 32,
            "job_id": "b" * 32,
            "backend_execution": {"engine_id": ENGINE, "matting_mode": "jianying-fine"},
        })

        result = await self.intake.start_from_asset(self.tasks[0][1])

        self.assertEqual((result["accepted"], result["status"], result["code"]),
                         (False, "BLOCKED", "VIDEOFUSION_LEGACY_MANUAL_STATUS"))
        self.assertFalse(self.repository.data["tasks"][0]["context"].get("person_review"))

    async def test_wrong_engine_and_changed_file_cannot_trigger_cutout(self):
        self._record(0)
        self._attach_transport()
        self.engine = "unrelated-test-engine"
        await self.intake._advance()
        self.assertFalse(self.posts)
        self.engine = ENGINE
        self.mode = "smart"
        await self.intake._advance()
        self.assertFalse(self.posts)
        self.mode = "jianying-fine"
        Path(self.repository.data["assets"][0]["storage_path"]).write_bytes(b"changed source")
        await self.intake._advance()
        self.assertFalse(self.posts)
        self.assertEqual(json.loads(self.intake.manifest.read_bytes())["entries"], [])

    async def test_default_intake_accepts_allowlisted_ready_jianying_backend(self):
        """An accepted backend can become the default without Factory edits."""
        self._record(0)
        self._attach_transport()
        self.engine = ENGINE
        with patch.dict("os.environ", {}, clear=True):
            await self.intake._advance()
        self.assertEqual(len(self.posts), 1)
        self.assertIs(self.posts[0]["automated_handoff"], True)

    async def test_rpa_execution_can_start_without_verified_export_profile_but_cannot_handoff(self):
        self._record(0)
        self._attach_transport()
        self.backend_ready = False
        self.capability_receipt = {
            "export_profile": {"verified": False, "ultra_clear": False,
                                "resolution": None, "frame_rate": None},
            "alpha": {"verified": True, "source": "jianying_pixel_mask"},
        }

        await self.intake._advance()

        self.assertEqual(len(self.posts), 1)
        receipt = self.intake.get(self.tasks[0][0])
        self.assertTrue(receipt["backend_execution"]["execution_capable"])
        self.assertIsNone(receipt["backend_execution"]["export_profile_verified"])
        self.assertFalse(receipt["backend_execution"]["export_profile_capability_advertised"])
        self.native_queue[0]["status"] = "running"
        await self.intake._advance()
        self.assertEqual(self.intake.get(self.tasks[0][0])["native_status"], "running")

        self.native_queue[0]["status"] = "handoff_pending"
        self.native_queue[0]["export_profile_verified"] = False
        await self.intake._advance()
        receipt = self.intake.get(self.tasks[0][0])
        self.assertEqual(receipt["native_status"], "handoff_pending")
        self.assertEqual(receipt["error_code"], "VIDEOFUSION_EXPORT_PROFILE_UNVERIFIED")
        result = await self.intake.start_from_asset(self.tasks[0][1])
        self.assertEqual((result["status"], result["code"]),
                         ("BLOCKED", "VIDEOFUSION_EXPORT_PROFILE_UNVERIFIED"))

    async def test_rpa_execution_allows_handoff_when_export_profile_is_verified(self):
        self._record(0)
        self._attach_transport()
        self.backend_ready = True

        await self.intake._advance()

        self.assertEqual(len(self.posts), 1)
        receipt = self.intake.get(self.tasks[0][0])
        self.assertTrue(receipt["backend_execution"]["execution_capable"])
        self.assertIsNone(receipt["backend_execution"]["export_profile_verified"])
        self.assertTrue(receipt["backend_execution"]["export_profile_capability_advertised"])
        self.native_queue[0]["status"] = "handoff_pending"
        self.native_queue[0]["export_profile_verified"] = True
        await self.intake._advance()
        receipt = self.intake.get(self.tasks[0][0])
        self.assertEqual(receipt["native_status"], "handoff_pending")
        self.assertIsNone(receipt.get("error_code"))

    async def test_job_export_readback_overrides_unknown_static_profile_capability(self):
        self._record(0)
        self._attach_transport()
        self.backend_ready = False
        self.capability_receipt = {
            "export_profile": {"verified": False, "ultra_clear": False,
                               "resolution": None, "frame_rate": None},
            "alpha": {"verified": True, "source": "jianying_pixel_mask"},
        }

        await self.intake._advance()
        self.assertEqual(len(self.posts), 1)
        self.native_queue[0]["status"] = "handoff_pending"
        self.native_queue[0]["export_profile_verified"] = True
        await self.intake._advance()

        receipt = self.intake.get(self.tasks[0][0])
        self.assertEqual(receipt["native_status"], "handoff_pending")
        self.assertIsNone(receipt.get("error_code"))
        self.assertTrue(receipt["backend_execution"]["export_profile_verified"])

    async def test_missing_export_profile_is_execution_capable_when_alpha_is_verified(self):
        self._record(0)
        self._attach_transport()
        self.backend_ready = False
        self.capability_receipt = {"alpha": {"verified": True, "source": "jianying_pixel_mask"}}

        await self.intake._advance()

        self.assertEqual(len(self.posts), 1)
        receipt = self.intake.get(self.tasks[0][0])
        self.assertTrue(receipt["backend_execution"]["execution_capable"])
        self.assertIsNone(receipt["backend_execution"]["export_profile_verified"])

    async def test_legacy_engine_names_cannot_enable_rvm_or_gru(self):
        self._record(0)
        self._attach_transport()
        for legacy_engine in ("rvm-mobilenetv3-fp32", "rvm-dual-scale", "jianying-independent-gru"):
            self.engine = legacy_engine
            await self.intake._advance()
            self.assertFalse(self.posts, legacy_engine)
            self.assertEqual(self.intake.get(self.tasks[0][0])["error_code"], "VIDEOFUSION_FINE_BACKEND_NOT_READY")
        self.engine = ENGINE
        await self.intake._advance()
        self.assertEqual(len(self.posts), 1)

    async def test_unsupported_backend_or_native_fallback_never_dispatches(self):
        original = self._record(0)
        self._attach_transport()
        self.engine = "unsupported-engine"
        self.mode = "smart-fine"
        await self.intake._advance()
        self.assertFalse(self.posts)
        saved = self.intake.get(self.tasks[0][0])
        self.assertEqual(saved["status"], "QUEUED")
        self.assertEqual(saved["queue_id"], original["queue_id"])
        self.assertEqual(saved["error_code"], "VIDEOFUSION_FINE_BACKEND_NOT_READY")
        self.assertIn("unsupported-engine", saved["message"])
        self.engine = ENGINE
        self.mode = "jianying-fine"
        self.fallback_backend = {"id": "jianying-native-reference"}
        await self.intake._advance()
        self.assertFalse(self.posts)
        self.fallback_backend = None
        self.backend_independent = False
        await self.intake._advance()
        self.assertFalse(self.posts)
        self.backend_independent = True
        await self.intake._advance()
        self.assertEqual(len(self.posts), 1)
        self.assertIsNone(self.intake.get(self.tasks[0][0])["error_code"])

    async def test_allowlisted_engine_requires_exact_execution_identity_and_automatic_alpha_handoff(self):
        self._record(0)
        self._attach_transport()
        # Runner/profile hashes are recorded as provenance, never used as
        # RVM/GRU selection pins for a UI-driven Jianying backend.
        self.engine_sha = "b" * 64
        self.backend_sha = "c" * 64
        self.profile_sha = "d" * 64
        self.execution_ready = False
        await self.intake._advance()
        self.assertFalse(self.posts)
        self.execution_ready = True
        self.engine_implementation = "server.rvm_dual_runner.run"
        await self.intake._advance()
        self.assertFalse(self.posts)
        self.engine_implementation = "server.jianying_ui_matting.run_jianying_fine_ui"
        self.backend_implementation = "server.local_ai_repair.run"
        await self.intake._advance()
        self.assertFalse(self.posts)
        self.backend_implementation = self.engine_implementation
        self.backend_engine = "legacy-engine"
        await self.intake._advance()
        self.assertFalse(self.posts)
        self.backend_engine = ENGINE
        self.review_required = True
        await self.intake._advance()
        self.assertFalse(self.posts)
        self.review_required = False
        self.automatic_handoff = False
        await self.intake._advance()
        self.assertFalse(self.posts)
        self.automatic_handoff = True
        self.cutout_only = False
        await self.intake._advance()
        self.assertFalse(self.posts)
        self.cutout_only = True
        with patch.dict("os.environ", {}, clear=True):
            await self.intake._advance()
        self.assertEqual(len(self.posts), 1)

    async def test_unverified_fine_can_execute_only_into_alpha_gated_automatic_workflow(self):
        self._record(0)
        self._attach_transport()
        self.backend_safe = False
        self.parity_override = "failed"
        await self.intake._advance()
        self.assertEqual(len(self.posts), 1)
        saved = self.repository.data["tasks"][0]["context"][KEY]
        self.assertEqual(saved["backend_execution"]["parity_status"], "failed")
        self.assertEqual(saved["backend_execution"]["fine_status"], "unverified")
        self.assertIs(saved["backend_execution"]["review_required"], False)
        self.assertIs(saved["backend_execution"]["automatic_handoff_after_alpha_quality_gate"], True)
        self.assertFalse(self.repository.data["tasks"][0]["context"].get("person_review"))

    async def test_capability_receipt_and_implementation_are_jianying_bound(self):
        self._record(0)
        self._attach_transport()
        self.engine_implementation = "server.local_ai_repair.run"
        await self.intake._advance()
        self.assertFalse(self.posts)
        self.engine_implementation = "server.jianying_ui_matting.run_jianying_fine_ui"
        self.capability_receipt = {
            "export_profile": {"verified": True, "ultra_clear": True,
                                "resolution": "1080P", "frame_rate": "60"},
            "alpha": {"verified": True, "source": "jianying_pixel_mask"},
            "engine_id": "rvm-dual-scale",
        }
        await self.intake._advance()
        self.assertFalse(self.posts)
        self.capability_receipt.pop("engine_id")
        self.capability_receipt["provider"] = "unrelated-provider"
        await self.intake._advance()
        self.assertFalse(self.posts)
        self.capability_receipt.pop("provider")
        self.backend_capability_receipt = {
            **self.capability_receipt,
            "alpha": {"verified": False, "source": "jianying_pixel_mask"},
        }
        await self.intake._advance()
        self.assertFalse(self.posts)
        self.backend_capability_receipt = None
        await self.intake._advance()
        self.assertEqual(len(self.posts), 1)

    async def test_quality_failed_first_result_does_not_starve_later_source(self):
        self._record(0)
        self._record(1)
        self._attach_transport()
        await self.intake._advance()
        self.native_queue[0]["status"] = "quality_failed"
        await self.intake._advance()
        first = self.intake.get(self.tasks[0][0])
        second = self.intake.get(self.tasks[1][0])
        self.assertEqual(first["native_status"], "quality_failed")
        self.assertEqual(second["native_status"], "queued")
        self.assertEqual(len(self.posts), 2)
        self.assertFalse(self.repository.data["tasks"][0]["context"].get("person_review"))
        result = await self.intake.start_from_asset(self.tasks[0][1])
        self.assertEqual((result["status"], result["code"], result["route"]),
                         ("BLOCKED", "VIDEOFUSION_CUTOUT_QUALITY_FAILED", "/cutout"))
        self.assertEqual(len(self.posts), 2)

    async def test_missing_native_receipt_after_timeout_recovers_once_by_same_handoff(self):
        self._record(0)
        self._attach_transport()
        self.lose_reply = True
        with self.assertRaises(httpx.ReadTimeout):
            await self.intake._advance()
        self.native_queue.clear()
        await self.intake._advance()
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(self.posts[0]["handoff_id"], self.posts[1]["handoff_id"])
        self.assertEqual(self.intake.get(self.tasks[0][0])["status"], "DISPATCHED")
        self.assertEqual(self.intake.get(self.tasks[0][0])["native_status"], "queued")
        await self.intake._advance()
        self.assertEqual(len(self.posts), 2)

    async def test_dispatched_but_missing_queue_entry_recovers_once(self):
        self._record(0)
        self._attach_transport()
        await self.intake._advance()
        self.assertEqual(self.intake.get(self.tasks[0][0])["status"], "DISPATCHED")
        self.native_queue.clear()
        await self.intake._advance()
        receipt = self.intake.get(self.tasks[0][0])
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(receipt["status"], "DISPATCHED")
        self.assertEqual(receipt["native_status"], "queued")
        self.assertEqual(receipt["dispatch_recovery_attempts"], 1)
        await self.intake._advance()
        self.assertEqual(len(self.posts), 2)

    async def test_refuses_to_dispatch_to_wrong_native_data_directory(self):
        self._record(0)
        self._attach_transport()
        self.data_root_override = str(self.storage / "different-instance")
        await self.intake._advance()
        self.assertEqual(self.posts, [])
        receipt = self.intake.get(self.tasks[0][0])
        self.assertEqual(receipt["status"], "QUEUED")
        self.assertEqual(receipt["error_code"], "VIDEOFUSION_RUNTIME_IDENTITY_MISMATCH")

    async def test_paused_collector_batch_does_not_block_finished_source_admission(self):
        task_id, asset_id = self.tasks[0][:2]
        sibling_id = self.tasks[1][0]
        self.repository.data["batches"].append({
            "id": "batch-collector-paused",
            "status": "PAUSED",
            "active_task_id": sibling_id,
            "task_ids": [task_id, sibling_id],
            "items": [
                {"task_id": task_id, "status": "WAITING_REVIEW", "stage": "review"},
                {"task_id": sibling_id, "status": "CREATED", "stage": "collector"},
            ],
        })
        result = await self.intake.start_from_asset(asset_id)
        self.assertTrue(result["accepted"])
        self.assertEqual(result["status"], "QUEUED")

    async def test_paused_batch_still_blocks_uncollected_or_downstream_stage(self):
        task_id, asset_id = self.tasks[0][:2]
        sibling_id, sibling_asset = self.tasks[1][:2]
        self.repository.data["batches"].append({
            "id": "batch-mixed-paused",
            "status": "PAUSED",
            "active_task_id": None,
            "task_ids": [task_id, sibling_id],
            "items": [
                {"task_id": task_id, "status": "CREATED", "stage": "collector"},
                {"task_id": sibling_id, "status": "WAITING_MANUAL", "stage": "background"},
            ],
        })
        first = await self.intake.start_from_asset(asset_id)
        second = await self.intake.start_from_asset(sibling_asset)
        self.assertEqual((first["status"], first["code"]), ("BLOCKED", "TASK_HAS_EXISTING_WORK"))
        self.assertEqual((second["status"], second["code"]), ("BLOCKED", "TASK_HAS_EXISTING_WORK"))

    async def test_handed_off_waiting_review_returns_blocked_instead_of_background_queued(self):
        task_id, asset_id = self.tasks[0][:2]
        queued = await self.intake.start_from_asset(asset_id)
        self.assertEqual(queued["status"], "QUEUED")
        task = next(t for t in self.repository.data["tasks"] if t["id"] == task_id)
        task["context"]["review_production_queue"]["native_status"] = "handed_off"
        task["status"] = "WAITING_REVIEW"
        task["current_stage"] = "person"
        task["context"].setdefault("production", {})["waiting"] = {
            "status": "WAITING_REVIEW",
            "reason": "VIDEOFUSION_SERIAL_QUEUE_REQUIRED",
            "stage": "person",
            "message": "当前人物没有对应的生产队列，未提交背景请求。",
        }
        result = await self.intake.start_from_asset(asset_id)
        self.assertFalse(result["accepted"])
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["code"], "VIDEOFUSION_SERIAL_QUEUE_REQUIRED")
        self.assertIn("VIDEOFUSION_SERIAL_QUEUE_REQUIRED", result["message"])
