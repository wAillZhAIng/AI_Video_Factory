import asyncio
import copy
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi import HTTPException

from app.config import Settings
from app.integrations.production_readiness import ProductionReadiness, STAGE_REQUIREMENTS
from app.integrations.production_service import ProductionService, TaskStopped
from test_real_review import MemoryRepository, ReviewFixture


class StageOnlyTests(ReviewFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.prepare("person")
        self.production.collector = SimpleNamespace(queue=AsyncMock(side_effect=AssertionError("no search")))
        self.production._saved_context = AsyncMock(return_value=({}, {"task_id": "unit-task", "source_video": "saved-source"}))
        self.production._video_stage = AsyncMock(return_value={"status": "READY"})
        self.production._asset = Mock(return_value=self.repository.state()["assets"][0])
        self.production._stage_status = Mock()
        self.production._quality = AsyncMock(return_value={"status": "PASS"})

    async def execute_stage(self, name, **extra):
        def queued(state):
            state["tasks"][0]["context"]["production"].update(requested_stage=name, **extra)
            state["batches"].append({"id": "isolated-batch", "status": "RUNNING", "task_ids": ["unit-task"],
                "items": [{"task_id": "unit-task", "status": "RUNNING", "stage": name}], "active_task_id": "unit-task"})
        self.repository.mutate(queued)
        self.production.cancels["isolated-batch"] = threading.Event()
        await self.production._task("isolated-batch", "unit-task")

    async def test_cutout_only_registers_person_quality_and_returns_before_paid_stages(self):
        self.production._asset.side_effect = [None, self.original_asset]
        await self.execute_stage("cutout")
        self.assertEqual([call.args[2] for call in self.production._video_stage.await_args_list], ["cutout"])
        self.production._quality.assert_awaited_once_with("isolated-batch", "unit-task", self.original_asset)
        self.production.collector.queue.assert_not_awaited()
        self.assertEqual(self.repository.state()["tasks"][0]["status"], "WAITING_REVIEW")
        self.assertTrue(any(row["asset_id"] == self.original_asset["id"] for row in self.repository.state()["reviews"]))

    async def test_collector_only_accepted_result_stops_before_cutout_and_paid_stages(self):
        self.production._checkpoint = AsyncMock()
        self.repository.mutate(lambda state: state["tasks"][0]["context"]["task_context"].update(video_id="unit-video"))
        await self.execute_stage("collector", previous_status="CREATED", retry=False)
        self.assertEqual(self.repository.state()["tasks"][0]["status"], "COLLECTED")
        self.production._checkpoint.assert_awaited_once_with("isolated-batch")
        self.production._video_stage.assert_not_awaited()
        self.production._quality.assert_not_awaited()
        self.production.collector.queue.assert_not_awaited()

    async def test_discovered_children_inherit_collector_only_boundary(self):
        def setup(state):
            parent = state["tasks"][0]
            parent["context"]["production"].update(requested_stage="collector", batch_id="isolated-batch", retry=False)
            child = copy.deepcopy(parent)
            child.update(id="unit-child", status="CREATED")
            child["context"]["production"] = {}
            state["tasks"].append(child)
            state["batches"].append({"id": "isolated-batch", "task_ids": ["unit-task"], "items": []})
        self.repository.mutate(setup)
        self.production._append_discovered("isolated-batch", "unit-task", ["unit-task", "unit-child"])
        state = self.repository.state()
        child = next(task for task in state["tasks"] if task["id"] == "unit-child")
        self.assertEqual(child["context"]["production"]["requested_stage"], "collector")
        self.assertEqual(child["status"], "QUEUED")
        self.assertEqual(state["batches"][0]["task_ids"], ["unit-task", "unit-child"])

    async def test_prompt_only_does_not_run_cutout_background_or_compose(self):
        await self.execute_stage("prompt")
        self.assertEqual([call.args[2] for call in self.production._video_stage.await_args_list], ["prompt"])
        self.production._quality.assert_not_awaited()
        self.production.collector.queue.assert_not_awaited()

    async def test_quality_only_reads_saved_person_without_other_providers(self):
        await self.execute_stage("quality")
        self.production._video_stage.assert_not_awaited()
        self.production._quality.assert_awaited_once()

    async def test_background_requires_explicit_prompt_before_queuing(self):
        with self.assertRaises(HTTPException) as error:
            await self.production.start(["unit-task"], retry=True, stage="background")
        self.assertEqual(error.exception.status_code, 422)
        self.assertEqual(self.repository.state()["batches"], [])

    async def test_retired_cutout_cannot_be_started_by_faking_a_local_dependency(self):
        self.production.readiness.check = AsyncMock(return_value={"ready": True, "checks": [{"name": "ComfyUI", "status": "READY"}]})
        with self.assertRaises(HTTPException) as error:
            await self.production.start(["unit-task"], retry=True, stage="cutout")
        self.assertEqual(error.exception.status_code, 409)
        self.assertIn("VIDEOFUSION_JIANYING_QUEUE_REQUIRED", error.exception.detail)

    async def test_rejected_review_stops_current_task_at_real_stage_boundary(self):
        self.production._checkpoint = AsyncMock()
        self.repository.mutate(lambda state: state["tasks"][0]["context"]["production"].update(rejected_review={"review_id": "unit-rejected"}))
        with self.assertRaises(TaskStopped):
            await self.production._task_checkpoint("isolated-batch", "unit-task")

    async def test_retired_local_cutout_dependency_cannot_create_manual_execution_path(self):
        def queued(state):
            task = state["tasks"][0]
            task["context"]["local_cutout"] = {"full_decode_verified": True}
            task["context"]["production"].pop("current_person_asset_id", None)
            state["batches"].append({"id": "isolated-batch", "status": "RUNNING", "active_task_id": task["id"],
                "items": [{"task_id": task["id"], "status": "RUNNING"}]})
        self.repository.mutate(queued)
        before_reviews = copy.deepcopy(self.repository.state()["reviews"])
        self.production._pause_dependency("isolated-batch", "unit-task", "cutout", {"code": "COMFYUI_OFFLINE", "message": "connection refused"})
        state = self.repository.state()
        # A stale Comfy/local dependency is not an actionable prerequisite
        # any more.  It must not manufacture a manual local-cutout recovery
        # path; normal historical state remains a review-visible pause.
        self.assertEqual(state["tasks"][0]["status"], "WAITING_REVIEW")
        self.assertEqual(state["batches"][0]["status"], "PAUSED")
        self.assertEqual(state["batches"][0]["items"][0]["status"], "QUEUED")
        self.assertEqual(state["reviews"], before_reviews)

    async def test_explicit_local_retry_is_retired_without_changing_review_history(self):
        self.repository.mutate(lambda state: state["tasks"][0]["context"]["production"].update(rejected_review={"review_id": "unit-rejected"}))
        with self.assertRaises(HTTPException) as error:
            await self.production.start(["unit-task"], retry=True, stage="cutout")
        production = self.repository.state()["tasks"][0]["context"]["production"]
        self.assertIn("VIDEOFUSION_JIANYING_QUEUE_REQUIRED", error.exception.detail)
        self.assertEqual(production["rejected_review"], {"review_id": "unit-rejected"})
        self.assertNotIn("rejected_review_history", production)


class StageReadinessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.collector = SimpleNamespace(rules=Mock(return_value={"sha256": "unit-rule"}), dry_run=Mock(return_value={"status": "MISSING", "checks": [{"name": "product_images", "ok": False}]}))
        self.vidbee = SimpleNamespace(readiness=AsyncMock(return_value={"status": "READY"}))
        self.video = SimpleNamespace(assets=SimpleNamespace(readiness=AsyncMock(
            side_effect=AssertionError("retired Comfy readiness must never be probed"))))
        self.prompt = SimpleNamespace(readiness=AsyncMock(return_value={"metadata": {"checks": []}}))
        settings = SimpleNamespace(storage_root=self.root, app_mode="integration", integration_dry_run=False)
        self.service = ProductionReadiness(settings, self.collector, self.vidbee, self.video, self.prompt)
        self.service._quality = Mock(return_value={"status": "READY"})
        self.service._media_tools = Mock(return_value={"status": "READY"})
        self.service._tiktok = Mock(return_value={"status": "READY"})

    async def test_cutout_checks_embedded_jianying_contract_without_browser_or_paid_probes(self):
        value = await self.service.check(True, stage="cutout", task_id="unit-task")
        self.assertTrue(value["ready"])
        self.assertEqual({row["name"] for row in value["checks"] if row["required"]}, STAGE_REQUIREMENTS["cutout"])
        self.assertEqual(next(row["status"] for row in value["checks"] if row["name"] == "Jianying Fine Matting"), "READY")
        self.video.assets.readiness.assert_not_awaited()
        self.vidbee.readiness.assert_not_awaited()
        self.prompt.readiness.assert_not_awaited()
        self.service._tiktok.assert_not_called()
        self.collector.dry_run.assert_not_called()
        self.assertEqual(next(row["status"] for row in value["checks"] if row["name"] == "Execution"), "READY")

    async def test_collector_input_dry_run_is_required_and_scoped_per_task(self):
        value = await self.service.check(True, stage="collector", task_id="unit-task")
        self.assertFalse(value["ready"])
        self.collector.dry_run.assert_called_once_with("unit-task")
        self.assertEqual(next(row["status"] for row in value["checks"] if row["name"] == "Collector"), "MISSING")
        self.video.assets.readiness.assert_not_awaited()
        self.prompt.readiness.assert_not_awaited()

    async def test_cache_does_not_reuse_jianying_ready_as_background_ready(self):
        self.assertTrue((await self.service.check(stage="cutout"))["ready"])
        value = await self.service.check(stage="background")
        self.assertFalse(value["ready"])
        self.prompt.readiness.assert_awaited_once()

    async def test_cutout_never_probes_retired_comfy_runtime(self):
        value = await self.service.check(True, stage="cutout", task_id="unit-task")
        self.assertTrue(value["ready"])
        self.video.assets.readiness.assert_not_awaited()
        self.assertNotIn("ComfyUI", {row["name"] for row in value["checks"]})
        self.assertEqual(value["paid_requests"], 0)

    async def test_compose_requires_videofusion_studio_never_comfy(self):
        composition = SimpleNamespace(readiness=AsyncMock(return_value={"metadata": {"checks": [
            {"name": "VideoFusion Studio", "status": "READY"},
        ]}}))
        self.service.composition = composition

        value = await self.service.check(True, stage="compose", task_id="unit-task")

        self.assertTrue(value["ready"])
        composition.readiness.assert_awaited_once()
        self.video.assets.readiness.assert_not_awaited()
        self.assertIn("VideoFusion Studio", {row["name"] for row in value["checks"] if row["required"]})
        self.assertNotIn("ComfyUI", {row["name"] for row in value["checks"]})


class ConfigRetirementTests(unittest.TestCase):
    def test_old_cutout_provider_settings_are_ignored_not_reactivated(self):
        settings = Settings(
            _env_file=None,
            factory_comfy_cutout_workflow="/old/cutout.json",
            factory_comfy_compose_workflow="/old/compose.json",
            factory_comfy_chunk_frames=99,
            matte_repair_timeout_seconds=1,
            ai_cutout_max_repair_rounds=9,
            ai_cutout_timeout_seconds=1,
            local_vision_url="http://127.0.0.1:12345",
            local_vision_model="retired-model",
            local_vision_timeout_seconds=1,
            videofusion_composition_enabled=False,
        )

        for field in (
            "factory_comfy_cutout_workflow", "factory_comfy_compose_workflow",
            "factory_comfy_chunk_frames", "matte_repair_timeout_seconds",
            "ai_cutout_max_repair_rounds", "ai_cutout_timeout_seconds",
            "local_vision_url", "local_vision_model", "local_vision_timeout_seconds",
            "videofusion_composition_enabled",
        ):
            self.assertFalse(hasattr(settings, field))


if __name__ == "__main__":
    unittest.main()
