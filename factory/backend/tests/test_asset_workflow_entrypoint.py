import tempfile
import unittest
from contextlib import ExitStack
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.config import Settings
from app.integrations.asset_registry import file_hash
from app.integrations.production_rules import factory_rule_snapshot
from app.integrations.source_review import fingerprint
from app.integrations.videofusion_source_queue import VideoFusionSourceQueue
from app.main import create_app
from app.repository import StateRepository


class AssetWorkflowEntrypointTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="factory-asset-workflow-")
        root = Path(self.temporary.name).resolve()
        self.config = Settings(app_mode="integration", integration_dry_run=True,
            database_url="sqlite:///" + str(root / "factory.db"), storage_root=root / "storage")
        self.config.storage_root.mkdir()
        fixture = StateRepository(self.config.database_url, Path(__file__).parents[1] / "app/seed.json")
        source_bytes = b"ASSET_WORKFLOW_SOURCE"
        source_sha256 = sha256(source_bytes).hexdigest()
        video_id = "7660626698181823758"
        video_url = f"https://www.tiktok.com/@fixture/video/{video_id}"
        context_id = "1" * 24

        def add(state):
            project_id = state["projects"][0]["id"]
            source_path = self.config.storage_root / "projects" / project_id / "tasks" / "asset-workflow-task" / "source" / source_sha256 / "Original.mp4"
            source_path.parent.mkdir(parents=True)
            source_path.write_bytes(source_bytes)
            self.source_path = source_path
            reference = self.config.storage_root / "product.jpg"
            reference.write_bytes(b"ASSET_WORKFLOW_REFERENCE")
            task = {**deepcopy(state["tasks"][0]), "id": "asset-workflow-task", "status": "COLLECTED",
                "execution_mode": "integration", "current_stage": "collector", "source_video_id": "asset-workflow-source",
                "project_id": project_id, "country": "墨西哥", "keyword": "asset-workflow",
                "context": {"task_context": {"task_id": "asset-workflow-task", "project_id": project_id,
                    "country": "墨西哥", "keyword": "asset-workflow", "product_id": state["tasks"][0]["product_id"], "product_images": [str(reference)],
                    "source_document": "UNIT_TEST_ONLY", "source_row": 1, "context_id": context_id,
                    "video_id": video_id, "video_url": video_url}},
                "collector_result": {"decision": "accepted"}}
            state["tasks"].append(task)
            template = deepcopy(state["assets"][0])
            state["assets"].append({**template, "id": "asset-workflow-source", "task_id": task["id"], "type": "source",
                "asset_type": "SOURCE_VIDEO", "name": source_path.name, "storage_path": str(source_path),
                "external_path": str(source_path), "sha256": source_sha256, "size": source_path.stat().st_size,
                "registry_status": "registered", "source_system": "TikTok_Auto", "legacy_reference": {}, "status": "downloaded",
                "legacy_context_id": context_id, "legacy_video_id": video_id, "source_url": video_url,
                "country": task["country"], "keyword": task["keyword"],
                "probe_metadata": {"path": str(source_path), "sha256": source_sha256, "verified": True,
                    "full_decode_verified": True, "file_size": source_path.stat().st_size, "mtime_ns": source_path.stat().st_mtime_ns}})

        fixture.mutate(add)
        fixture.engine.dispose()
        with patch.dict("os.environ", {"FACTORY_MANAGE_VIDEOFUSION": "0"}):
            self.app = create_app(self.config)
        self.client = TestClient(self.app)

    def tearDown(self):
        self.client.close()
        self.app.state.repository.engine.dispose()
        self.app.state.maintenance_lease.close()
        self.temporary.cleanup()

    def test_registered_source_never_falls_back_when_embedded_queue_is_unavailable(self):
        with patch.object(self.app.state.production, "start", AsyncMock()) as start:
            response = self.client.post("/api/assets/asset-workflow-source/start-production")
            self.assertEqual(response.status_code, 503, response.text)
            self.assertIn("VIDEOFUSION_JIANYING_QUEUE_UNAVAILABLE", response.text)
            start.assert_not_awaited()

    def test_disabled_embedded_queue_does_not_inspect_or_reuse_legacy_cutout_runs(self):
        def active(state):
            state["runs"].append({"id": "asset-workflow-run", "task_id": "asset-workflow-task", "stage": "cutout",
                "status": "running", "progress": 1, "logs": [], "provider": "UnitFixture", "created_at": "2026-01-01T00:00:00Z"})
        self.app.state.repository.mutate(active)
        with patch.object(self.app.state.production, "start", AsyncMock()) as start:
            response = self.client.post("/api/assets/asset-workflow-source/start-production")
            self.assertEqual(response.status_code, 503, response.text)
            start.assert_not_awaited()

    def test_disabled_embedded_queue_does_not_start_invalid_source_through_legacy_path(self):
        with patch("app.integrations.production_service.probe_media", side_effect=ValueError("not media")), \
                patch.object(self.app.state.production, "start", AsyncMock()) as start:
            response = self.client.post("/api/assets/asset-workflow-source/start-production")
            self.assertEqual(response.status_code, 503, response.text)
            self.assertIn("VIDEOFUSION_JIANYING_QUEUE_UNAVAILABLE", response.text)
            start.assert_not_awaited()

    def _managed_source_start(self, *, count=1):
        with patch.dict("os.environ", {"FACTORY_MANAGE_VIDEOFUSION": "1"}), ExitStack() as stack:
            config = self.config.model_copy(update={"production_recovery_enabled": True, "integration_dry_run": False})
            app = create_app(config)
            state = app.state
            # Avoid lifespan startup. The endpoint persists intake but this fixture
            # never starts a worker or queues external requests.
            client = TestClient(app)
            stack.callback(state.maintenance_lease.close)
            stack.callback(state.repository.engine.dispose)
            stack.callback(client.close)
            self.assertIsInstance(state.review_intake, VideoFusionSourceQueue)
            intake = stack.enter_context(patch.object(state.review_intake, "start_from_asset",
                wraps=state.review_intake.start_from_asset))
            legacy_start = stack.enter_context(patch.object(state.production, "start_from_source_asset", AsyncMock()))
            before = state.repository.state()
            results = []
            current = []
            for _ in range(count):
                results.append(client.post("/api/assets/asset-workflow-source/start-production"))
                current.append(state.repository.state())
            self.assertEqual(intake.await_count, count)
            self.assertTrue(all(call.args == ("asset-workflow-source",) for call in intake.await_args_list))
            legacy_start.assert_not_awaited()
            self.assertEqual(state.production.providers["cutout"].provider, "jianying-ui-rpa-boundary")
            self.assertIsNone(state.local_cutout)
            return results, before, current

    def _assert_managed_adoption(self, response, before, after):
        self.assertEqual(response.status_code, 202, response.text)
        result = response.json()
        self.assertTrue(result["accepted"], result)
        self.assertEqual(result["status"], "QUEUED")
        self.assertEqual(result["route"], "/cutout")
        self.assertEqual(result["queue_entry"]["source_asset_id"], "asset-workflow-source")
        self.assertEqual(result["queue_entry"]["provider"], "videofusion-studio")
        self.assertEqual(result["queue_entry"]["origin"], "ASSET_OPERATOR")
        previous = next(task for task in before["tasks"] if task["id"] == "asset-workflow-task")
        updated = next(task for task in after["tasks"] if task["id"] == "asset-workflow-task")
        self.assertEqual(updated["collector_result"], previous["collector_result"])
        self.assertEqual(updated["context"].get("collector_auto_triage"), previous["context"].get("collector_auto_triage"))
        self.assertEqual(updated["context"].get("source_watermark_reviews"), previous["context"].get("source_watermark_reviews"))
        self.assertEqual(after["reviews"], before["reviews"])
        self.assertEqual(after["runs"], before["runs"])
        self.assertEqual(after["batches"], before["batches"])
        self.assertEqual([audit["entity_id"] for audit in after["audits"]
            if audit["task_id"] == updated["id"] and audit["action"] == "videofusion.asset_source_adopted"],
            [result["queue_entry"]["adoption_id"]])
        return result

    def test_managed_source_manually_adopts_quarantine_only_once(self):
        def quarantine(state):
            task = next(row for row in state["tasks"] if row["id"] == "asset-workflow-task")
            task.update(status="QUARANTINED", collector_result={"decision": "manual_review",
                "decision_reason": "semantic_uncertain", "product_match_confidence": 0.85,
                "reference_product_match": "pass", "product_match": "pass",
                "ai_origin": "uncertain", "cutout_suitability": "uncertain", "watermark_detected": None})
            task["context"]["task_context"]["factory_rules"] = factory_rule_snapshot({"product_match_min_confidence": 0.9})
            task["context"]["collector_auto_triage"] = {"decision": "QUARANTINED",
                "reason": "PRODUCT_CONFIDENCE_BELOW_THRESHOLD"}

        self.app.state.repository.mutate(quarantine)
        (first, repeated), before, (adopted, after_repeat) = self._managed_source_start(count=2)
        saved = self._assert_managed_adoption(first, before, adopted)
        self.assertEqual(repeated.status_code, 202, repeated.text)
        self.assertEqual(repeated.json()["queue_entry"]["queue_id"], saved["queue_entry"]["queue_id"])
        self.assertEqual(after_repeat, adopted)

    def test_managed_source_manually_adopts_with_pending_watermark_review(self):
        def pending_review(state):
            task = next(row for row in state["tasks"] if row["id"] == "asset-workflow-task")
            source = next(row for row in state["assets"] if row["id"] == "asset-workflow-source")
            task.update(status="WAITING_REVIEW", current_stage="review", collector_result={"decision": "manual_review",
                "decision_reason": "watermark_unverified", "download_status": "completed"})
            review = {"id": "review-asset-workflow-watermark", "task_id": task["id"], "asset_id": source["id"],
                "status": "pending", "issues": ["WATERMARK_UNVERIFIED"], "note": "待核验原片水印"}
            state["reviews"].append(review)
            evidence = {"scope": "SOURCE_WATERMARK_ONLY", "source_asset_id": source["id"],
                "source_sha256": source["sha256"], "source_video_id": task["source_video_id"],
                "task_context": deepcopy(task["context"]["task_context"])}
            task["context"]["source_watermark_reviews"] = [{"review_id": review["id"], "asset_id": source["id"],
                "status": "pending", "evidence": evidence, "fingerprint": fingerprint(evidence)}]

        self.app.state.repository.mutate(pending_review)
        (response,), before, (after,) = self._managed_source_start()
        self._assert_managed_adoption(response, before, after)

    def test_managed_source_does_not_resume_paused_production(self):
        def pause(state):
            task = next(row for row in state["tasks"] if row["id"] == "asset-workflow-task")
            task["status"] = "PAUSED"
            task["context"]["production"] = {"requested_action": "pause"}

        self.app.state.repository.mutate(pause)
        (response,), before, (after,) = self._managed_source_start()
        self.assertEqual(response.status_code, 202, response.text)
        self.assertFalse(response.json()["accepted"])
        self.assertEqual(after, before)

    def test_managed_source_does_not_adopt_changed_file(self):
        self.source_path.write_bytes(b"ASSET_WORKFLOW_CHANGED")
        (response,), before, (after,) = self._managed_source_start()
        self.assertEqual(response.status_code, 202, response.text)
        self.assertFalse(response.json()["accepted"])
        self.assertEqual(after, before)

    def test_managed_source_does_not_replay_unknown_request(self):
        def unknown(state):
            state["runs"].append({"id": "asset-workflow-unknown-run", "task_id": "asset-workflow-task",
                "stage": "background", "status": "failed", "progress": 5, "logs": [], "provider": "UnitFixture",
                "error_code": "UNKNOWN_EXTERNAL_REQUEST", "created_at": "2026-01-01T00:00:00Z"})

        self.app.state.repository.mutate(unknown)
        (response,), before, (after,) = self._managed_source_start()
        self.assertEqual(response.status_code, 202, response.text)
        self.assertFalse(response.json()["accepted"])
        self.assertEqual(response.json()["code"], "UNKNOWN_EXTERNAL_REQUEST")
        self.assertEqual(after, before)

    def _add_approved_person(self, state, person_id):
        task = next(row for row in state["tasks"] if row["id"] == "asset-workflow-task")
        task["context"].setdefault("production", {})["current_person_asset_id"] = person_id
        template = deepcopy(next(row for row in state["assets"] if row["id"] == "asset-workflow-source"))
        manifest = self.config.storage_root / f"{person_id}.json"
        manifest.write_text('{"fixture":true}', encoding="utf-8")
        state["assets"].append({**template, "id": person_id, "task_id": task["id"], "type": "person",
            "asset_type": "PERSON_VIDEO", "status": "approved", "legacy_reference": {"execution_scope": "PRODUCTION",
            "manifest_path": str(manifest), "manifest_sha256": file_hash(manifest)}})
        state["reviews"].append({"id": f"review-{person_id}", "task_id": task["id"], "asset_id": person_id,
            "status": "approved", "issues": [], "note": "既有人像已批准"})
        return task

    def test_registered_person_enters_background_pipeline_without_cutout(self):
        person_id = "asset-workflow-person"
        self.app.state.repository.mutate(lambda state: self._add_approved_person(state, person_id))
        started = {"accepted": True, "batch_id": "asset-workflow-background-batch", "task_ids": ["asset-workflow-task"], "status": "queued"}
        with patch.object(self.app.state.production, "_alpha_available", return_value=True), \
                patch("app.integrations.production_service.probe_media", return_value={"duration": 2.0, "width": 1080, "height": 1920, "fps": 30.0}), \
                patch.object(self.app.state.production, "start", AsyncMock(return_value=started)) as start, \
                patch.object(self.app.state.production, "launch", AsyncMock()) as launch:
            response = self.client.post(f"/api/assets/{person_id}/start-production")
            self.assertEqual(response.status_code, 202, response.text)
            body = response.json()
            self.assertEqual(body["asset_id"], person_id)
            self.assertEqual(body["stage"], "prompt")
            self.assertEqual(body["route"], "/background?task=asset-workflow-task")
            self.assertFalse(body["reused"])
            start.assert_awaited_once_with(["asset-workflow-task"], retry=False, stage="prompt",
                                           prompt_id=None, person_asset_id=person_id, serial_queue_id=None,
                                           _serial_authorization_retry=None)
            launch.assert_awaited_once_with("asset-workflow-background-batch")

    def test_person_entrypoint_reuses_active_background_run(self):
        person_id = "asset-workflow-person-active"

        def add_person(state):
            task = self._add_approved_person(state, person_id)
            state["runs"].append({"id": "asset-workflow-person-run", "task_id": task["id"], "stage": "prompt",
                "status": "running", "progress": 1, "logs": [], "provider": "UnitFixture", "created_at": "2026-01-01T00:00:00Z"})

        self.app.state.repository.mutate(add_person)
        with patch.object(self.app.state.production, "_alpha_available", return_value=True), \
                patch("app.integrations.production_service.probe_media", return_value={"duration": 2.0, "width": 1080, "height": 1920, "fps": 30.0}), \
                patch.object(self.app.state.production, "start", AsyncMock()) as start:
            response = self.client.post(f"/api/assets/{person_id}/start-production")
            self.assertEqual(response.status_code, 202, response.text)
            body = response.json()
            self.assertTrue(body["reused"])
            self.assertEqual(body["stage"], "prompt")
            self.assertEqual(body["route"], "/background?task=asset-workflow-task")
            start.assert_not_awaited()

    def test_person_entrypoint_selects_background_after_prompt_set_is_ready(self):
        person_id = "asset-workflow-person-ready-prompts"

        def add_person_and_prompts(state):
            task = self._add_approved_person(state, person_id)
            template_prompt = deepcopy(state["prompts"][0])
            state["prompts"] = [{**template_prompt, "id": f"asset-workflow-prompt-{ordinal}", "task_id": task["id"],
                "ordinal": ordinal, "status": "READY", "prompt": "scene", "negative_prompt": "",
                "scene_type": "studio", "fingerprint": f"fingerprint-{ordinal}"} for ordinal in range(1, 21)]

        self.app.state.repository.mutate(add_person_and_prompts)
        started = {"accepted": True, "batch_id": "asset-workflow-background-batch", "task_ids": ["asset-workflow-task"], "status": "queued"}
        with patch.object(self.app.state.production, "_alpha_available", return_value=True), \
                patch("app.integrations.production_service.probe_media", return_value={"duration": 2.0, "width": 1080, "height": 1920, "fps": 30.0}), \
                patch.object(self.app.state.production, "start", AsyncMock(return_value=started)) as start, \
                patch.object(self.app.state.production, "launch", AsyncMock()) as launch:
            response = self.client.post(f"/api/assets/{person_id}/start-production")
            self.assertEqual(response.status_code, 202, response.text)
            body = response.json()
            self.assertEqual(body["stage"], "background")
            self.assertEqual(body["route"], "/background?task=asset-workflow-task")
            start.assert_awaited_once_with(["asset-workflow-task"], retry=False, stage="background",
                                           prompt_id="asset-workflow-prompt-1", person_asset_id=person_id,
                                           serial_queue_id=None, _serial_authorization_retry=None)
            launch.assert_awaited_once_with("asset-workflow-background-batch")


if __name__ == "__main__":
    unittest.main()
