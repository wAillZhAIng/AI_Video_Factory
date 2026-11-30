import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import HTTPException

from app.integrations.production_readiness import ProductionReadiness, stage_requirements
from app.integrations.production_service import HistoryRetiredStopped, ProductionService
from app.integrations.legacy import video_adapter
from app.integrations.jianying_person_assets import is_retired_manual_asset


class RetiredCutoutBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.service = ProductionService.__new__(ProductionService)
        self.service.jianying_cutout_only = True

    def test_historic_cutout_record_is_visible_but_not_repairable(self):
        task = {
            "id": "task-retired",
            "context": {"ai_cutout_jobs": [{
                "run_id": "run-retired",
                "provider": "local",
                "status": "FAILED",
                "source_sha256": "a" * 64,
            }]},
        }

        plan = self.service._ai_cutout_repair_plan({"tasks": [task]}, task)

        self.assertEqual(plan["repair_domain"], "retired_cutout")
        self.assertEqual(plan["action"], "NONE")
        self.assertFalse(plan["can_auto_repair"])
        self.assertEqual(plan["error_code"], "LEGACY_CUTOUT_RECORD_RETIRED")
        self.assertEqual(plan["run_id"], "run-retired")

    def test_historic_cutout_plan_stays_retired_when_legacy_toggle_is_false(self):
        """A stale environment setting cannot restore the old repair planner."""
        self.service.jianying_cutout_only = False
        task = {
            "id": "task-retired-toggle",
            "context": {"ai_cutout_jobs": [{
                "run_id": "run-retired-toggle",
                "provider": "cloud",
                "status": "FAILED",
                "source_sha256": "b" * 64,
            }]},
        }

        plan = self.service._ai_cutout_repair_plan({"tasks": [task]}, task)

        self.assertEqual(plan["repair_domain"], "retired_cutout")
        self.assertEqual(plan["action"], "NONE")
        self.assertFalse(plan["can_auto_repair"])
        self.assertEqual(plan["error_code"], "LEGACY_CUTOUT_RECORD_RETIRED")

    def test_source_entry_rejects_legacy_local_cutout_before_any_old_pipeline_access(self):
        service = ProductionService.__new__(ProductionService)

        with self.assertRaises(HTTPException) as error:
            asyncio.run(service.start_from_source_asset("asset-retired", local_cutout=Mock()))

        self.assertEqual(error.exception.status_code, 409)
        self.assertIn("VIDEOFUSION_JIANYING_QUEUE_REQUIRED", error.exception.detail)
        self.assertIn("local_cutout", error.exception.detail)

    def test_checkpoint_route_stays_retired_when_compatibility_flag_is_false(self):
        service = ProductionService.__new__(ProductionService)
        service.jianying_cutout_only = False

        with self.assertRaises(HTTPException) as error:
            asyncio.run(service.resume_cutout_checkpoint("task-old-checkpoint"))

        self.assertEqual(error.exception.status_code, 409)
        self.assertIn("VIDEOFUSION_JIANYING_QUEUE_REQUIRED", error.exception.detail)

    def test_old_ai_handoff_parameters_fail_before_any_start_dispatch(self):
        service = ProductionService.__new__(ProductionService)
        service.settings = SimpleNamespace(app_mode="integration")

        with self.assertRaises(HTTPException) as error:
            asyncio.run(service.start(
                ["task-old-handoff"], stage="quality", person_asset_id="person-old",
                ai_handoff_run_id="run-old-handoff",
            ))

        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(error.exception.detail, "LEGACY_CUTOUT_RECEIPT_RETIRED")

    def test_cutout_stage_is_blocked_even_when_compatibility_flag_is_false(self):
        service = ProductionService.__new__(ProductionService)
        service.jianying_cutout_only = False
        service._wait = Mock()

        result = asyncio.run(service._video_stage(
            "batch", "task", "cutout", {"source_video": "/unused.mp4"}
        ))

        self.assertEqual(result["error_code"], "VIDEOFUSION_JIANYING_QUEUE_REQUIRED")
        service._wait.assert_called_once()

    def test_generic_stage_runner_cannot_bypass_jianying_cutout_boundary(self):
        service = ProductionService.__new__(ProductionService)

        with self.assertRaises(HistoryRetiredStopped) as error:
            asyncio.run(service._stage(
                "old-batch", "old-task", "cutout", "FactoryAICutout",
                lambda *_args: AssertionError("retired provider must not execute"),
            ))

        self.assertIn("VIDEOFUSION_JIANYING_QUEUE_REQUIRED", str(error.exception))

    def test_generic_result_registration_rejects_stale_person_video(self):
        service = ProductionService.__new__(ProductionService)

        with self.assertRaises(HistoryRetiredStopped) as error:
            service._record_result(
                "old-task", "old-run", "cutout",
                {"assets": [{"asset_type": "PERSON_VIDEO"}]}, {}, 0.0, None, None,
            )

        self.assertIn("LEGACY_CUTOUT_OUTPUT_RETIRED", str(error.exception))

    def test_factory_person_asset_cannot_fall_through_to_legacy_fingerprint_path(self):
        task = {
            "id": "task-old-person",
            "context": {"production": {"current_person_asset_id": "person-old"}},
        }
        state = {
            "tasks": [task],
            "assets": [{
                "id": "person-old", "task_id": task["id"], "type": "person",
                "source_system": "LegacyComfyUIAdapter", "registry_status": "registered",
                "status": "READY", "legacy_reference": {},
            }],
        }
        self.service.repository = SimpleNamespace(state=lambda: state)

        self.assertIsNone(self.service._asset(task["id"], "person"))

    def test_handoff_marker_is_treated_as_retired_cutout_context(self):
        task = {
            "id": "task-old-marker",
            "context": {"production": {"ai_person_handoff": {
                "run_id": "run-old-marker", "person_asset_id": "person-old-marker",
            }}},
        }

        self.assertTrue(self.service._legacy_cutout_context_present(task))

    def test_local_resume_worker_method_was_physically_removed(self):
        service = ProductionService.__new__(ProductionService)

        self.assertFalse(hasattr(service, "_local_resume"))

    def test_historic_person_handoff_cannot_load_a_retired_executor(self):
        with self.assertRaises(HTTPException) as error:
            self.service._validate_ai_person_handoff({}, "task-retired", "run-retired", "asset-retired")
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(error.exception.detail, "LEGACY_CUTOUT_RECEIPT_RETIRED")

    def test_explicit_legacy_repair_provider_fails_closed(self):
        with self.assertRaises(HTTPException) as error:
            asyncio.run(self.service.repair("task-retired", repair_provider="local"))
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(error.exception.detail, "VIDEOFUSION_JIANYING_QUEUE_REQUIRED")

    def test_active_boundary_source_has_no_legacy_cutout_imports(self):
        root = Path(__file__).resolve().parents[1]
        production = (root / "app" / "integrations" / "production_service.py").read_text(encoding="utf-8")
        quality = (root / "app" / "integrations" / "quality_adapter.py").read_text(encoding="utf-8")
        compose = (root / "app" / "integrations" / "legacy" / "videofusion_compose_worker.py").read_text(encoding="utf-8")
        self.assertNotIn("from app.integrations.ai_cutout", production)
        self.assertNotIn("composition_time_repair", production.split("class ProductionService", 1)[0])
        self.assertNotIn("def _local_resume", production)
        self.assertNotIn("def _validate_ai_repaired_parent", production)
        self.assertNotIn("def _applied_repair_lineage", production)
        self.assertNotIn("source_gap_review", quality)
        self.assertNotIn("cutout/server/background_composition", compose)

    def test_readiness_uses_embedded_jianying_and_factory_renderer(self):
        requirements = stage_requirements("cutout", jianying=True)
        self.assertIn("Jianying Fine Matting", requirements)
        self.assertNotIn("ComfyUI", requirements)
        self.assertNotIn("Person Asset", requirements)
        self.assertEqual(ProductionReadiness._jianying_fine()["status"], "READY")

    def test_factory_composition_is_pinned_even_when_legacy_toggle_is_false(self):
        """An old .env value cannot rebuild the retired Comfy composer."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = SimpleNamespace(
                legacy_video_auto_root=root,
                storage_root=root,
                legacy_video_auto_python=Path(sys.executable),
                legacy_video_timeout_seconds=1,
                # Simulates a pre-migration environment file.
                videofusion_composition_enabled=False,
            )
            compose = Mock(name="VideoFusionComposeAdapter")
            repository = SimpleNamespace(read_settings=lambda: {"production_policy": {}}, state=lambda: {})
            with patch("app.integrations.production_service.VideoFusionComposeAdapter", return_value=compose) as factory_compose, \
                 patch("app.integrations.production_service.LegacyPromptAdapter", return_value=Mock()), \
                 patch("app.integrations.production_service.BackgroundRPAAdapter", return_value=Mock()), \
                 patch("app.integrations.production_service.VidbeeDownloaderAdapter", return_value=Mock()), \
                 patch("app.integrations.production_service.SourceWatermarkReview", return_value=Mock()), \
                 patch("app.integrations.production_service.AssetRegistry", return_value=Mock()), \
                 patch("app.integrations.production_service.ProductionReadiness", return_value=Mock()):
                service = ProductionService(repository, Mock(), settings, Mock())

        self.assertTrue(service.videofusion_composition)
        self.assertIs(service.providers["compose"], compose)
        factory_compose.assert_called_once()
        source = Path(__file__).resolve().parents[1] / "app" / "integrations" / "production_service.py"
        # Historical record readers may retain the literal provider name, but
        # the live import boundary must not import its implementation.
        imports = source.read_text(encoding="utf-8").split("class HistoryRetiredStopped", 1)[0]
        self.assertNotIn("LegacyComposeAdapter", imports)

    def test_retired_comfy_adapters_are_absent_while_active_adapters_remain_importable(self):
        self.assertFalse(hasattr(video_adapter, "LegacyComfyUIAdapter"))
        self.assertFalse(hasattr(video_adapter, "LegacyComposeAdapter"))
        self.assertTrue(issubclass(video_adapter.LegacyPromptAdapter, video_adapter.LegacyVideoAdapter))
        self.assertTrue(issubclass(video_adapter.BackgroundRPAAdapter, video_adapter.LegacyVideoAdapter))
        self.assertTrue(issubclass(video_adapter.VideoFusionComposeAdapter, video_adapter.LegacyVideoAdapter))
        self.assertEqual(video_adapter.VideoFusionComposeAdapter.stages, ("compose",))

    def test_retired_comfy_clock_intent_is_preserved_but_never_executed(self):
        state = {
            "tasks": [{
                "id": "task-retired-clock", "status": "QUEUED", "current_stage": "compose",
                "context": {"production": {"composition_time_repair": {"status": "AUTHORIZED", "key": "old"}}},
            }],
            "batches": [{
                "id": "batch-retired-clock", "status": "RUNNING", "active_task_id": "task-retired-clock",
                "items": [{"task_id": "task-retired-clock", "status": "RUNNING", "stage": "compose"}],
            }],
            "audits": [],
        }

        class Repository:
            def mutate(self, callback):
                return callback(state)

        service = ProductionService.__new__(ProductionService)
        service.repository = Repository()
        service._retire_legacy_composition_clock_intent("batch-retired-clock", "task-retired-clock")

        intent = state["tasks"][0]["context"]["production"]["composition_time_repair"]
        self.assertEqual(intent["status"], "RETIRED")
        self.assertEqual(intent["error_code"], "LEGACY_COMFY_COMPOSITION_RETIRED")
        self.assertEqual(state["tasks"][0]["status"], "FAILED")
        self.assertEqual(state["batches"][0]["status"], "PAUSED")
        self.assertEqual(state["batches"][0]["items"][0]["status"], "PAUSED")

    def test_server_does_not_register_legacy_matte_repair_or_checkpoint_execution(self):
        backend = Path(__file__).resolve().parents[1] / "app"
        main = (backend / "main.py").read_text(encoding="utf-8")
        production = (backend / "integrations" / "production_service.py").read_text(encoding="utf-8")
        self.assertNotIn("from app.integrations.matte_repair", main)
        self.assertNotIn("create_repair_router(", main)
        self.assertIn("VIDEOFUSION_JIANYING_QUEUE_REQUIRED：旧 Comfy 抠像检查点恢复已永久停用", main)
        self.assertIn("_retire_legacy_composition_clock_intent", production)
        self.assertNotIn("from app.integrations import composition_time_repair", production)
        self.assertNotIn("await self._run_composition_time_repair(batch_id, task)", production)

    def test_active_production_does_not_import_or_call_manual_compose(self):
        source = (Path(__file__).resolve().parents[1] / "app" / "integrations" / "production_service.py").read_text(encoding="utf-8")
        self.assertNotIn("from app.integrations.manual_compose", source)
        self.assertNotIn("self.manual_compose", source)
        self.assertIn("verified_jianying_person_pair", source)
        self.assertIn("_retire_legacy_manual_execution", source)

    def test_jianying_export_asset_is_not_misclassified_as_retired_manual_asset(self):
        self.assertFalse(is_retired_manual_asset({
            "type": "person", "source_system": "VideoFusionPersonImport",
            "legacy_reference": {"jianying_export_import": True},
        }))
        self.assertTrue(is_retired_manual_asset({
            "type": "person", "source_system": "FactoryManualCompose",
            "legacy_reference": {"execution_scope": "PRODUCTION"},
        }))

    def test_stale_manual_context_is_retired_without_a_renderer(self):
        state = {
            "tasks": [{
                "id": "task-retired-manual", "status": "RUNNING", "current_stage": "compose",
                "context": {"production_strategy": "manual_compose", "manual_compose": {
                    "auto_resume_required": True,
                    "saved_backgrounds": {"status": "AUTHORIZED"},
                }, "production": {}},
            }],
            "batches": [{
                "id": "batch-retired-manual", "status": "RUNNING", "active_task_id": "task-retired-manual",
                "items": [{"task_id": "task-retired-manual", "status": "RUNNING", "stage": "compose"}],
            }],
            "stages": [{"task_id": "task-retired-manual", "name": "compose", "status": "running"}],
            "audits": [],
        }

        class Repository:
            def mutate(self, callback):
                return callback(state)

        service = ProductionService.__new__(ProductionService)
        service.repository = Repository()
        service._retire_legacy_manual_execution(
            "task-retired-manual", "UNIT_TEST_MANUAL_RETIRE", batch_id="batch-retired-manual"
        )

        task = state["tasks"][0]
        self.assertEqual(task["status"], "WAITING_MANUAL")
        self.assertNotIn("production_strategy", task["context"])
        self.assertEqual(task["context"]["manual_compose"]["saved_backgrounds"]["status"], "RETIRED")
        self.assertEqual(task["context"]["retired_manual_compose"]["reason"], "UNIT_TEST_MANUAL_RETIRE")
        self.assertEqual(state["batches"][0]["status"], "PAUSED")
        self.assertEqual(state["batches"][0]["items"][0]["status"], "PAUSED")
        self.assertEqual(state["stages"][0]["status"], "failed")

    def test_stale_cutout_context_is_retired_without_rewriting_historical_evidence(self):
        state = {
            "tasks": [{
                "id": "task-retired-cutout", "status": "RUNNING", "current_stage": "cutout",
                "context": {
                    "local_cutout": {"status": "RUNNING", "full_decode_verified": True},
                    "ai_cutout_jobs": [{"run_id": "run-old", "provider": "local", "status": "FAILED"}],
                    "production": {},
                },
            }],
            "assets": [],
            "batches": [{
                "id": "batch-retired-cutout", "status": "RUNNING", "active_task_id": "task-retired-cutout",
                "items": [{"task_id": "task-retired-cutout", "status": "RUNNING", "stage": "cutout"}],
            }],
            "stages": [{"task_id": "task-retired-cutout", "name": "cutout", "status": "running"}],
            "audits": [],
        }

        class Repository:
            def mutate(self, callback):
                return callback(state)

        service = ProductionService.__new__(ProductionService)
        service.repository = Repository()
        changed = service._retire_legacy_cutout_execution(
            "task-retired-cutout", "UNIT_TEST_CUTOUT_RETIRE", batch_id="batch-retired-cutout"
        )

        task = state["tasks"][0]
        self.assertTrue(changed)
        self.assertEqual(task["status"], "WAITING_MANUAL")
        self.assertEqual(task["context"]["local_cutout"], {"status": "RUNNING", "full_decode_verified": True})
        self.assertEqual(task["context"]["ai_cutout_jobs"][0]["status"], "FAILED")
        self.assertEqual(task["context"]["retired_cutout"]["reason"], "UNIT_TEST_CUTOUT_RETIRE")
        self.assertEqual(task["context"]["production"]["legacy_cutout_retired"]["status"], "RETIRED")
        self.assertEqual(state["batches"][0]["status"], "PAUSED")
        self.assertEqual(state["batches"][0]["items"][0]["status"], "PAUSED")
        self.assertEqual(state["stages"][0]["status"], "failed")

    def test_current_jianying_import_keeps_background_compose_eligible_despite_old_cutout_history(self):
        task = {
            "id": "task-jianying-replacement",
            "context": {
                "ai_cutout_jobs": [{"run_id": "run-old", "status": "FAILED"}],
                "production": {"current_person_asset_id": "person-jianying"},
            },
        }
        state = {
            "tasks": [task],
            "assets": [{
                "id": "person-jianying", "task_id": task["id"], "type": "person",
                "registry_status": "registered", "status": "READY",
                "source_system": "VideoFusionPersonImport",
            }],
        }

        self.assertFalse(self.service._legacy_cutout_requires_retirement(state, task))

    def test_retired_comfy_clock_plan_never_returns_a_runnable_action(self):
        task = {
            "id": "task-clock-history",
            "context": {"production": {"composition_time_repair": {"status": "AUTHORIZED", "key": "old"}}},
        }

        plan = self.service._composition_time_repair_plan({"tasks": [task]}, task, [])

        self.assertEqual(plan["repair_domain"], "retired_composition")
        self.assertEqual(plan["action"], "NONE")
        self.assertFalse(plan["can_auto_repair"])
        self.assertEqual(plan["error_code"], "LEGACY_COMFY_COMPOSITION_RETIRED")

    def test_direct_legacy_repair_dispatch_is_retired(self):
        cutout = ProductionService._studio_repair_policy({"action": "REPAIR_AI_CUTOUT", "can_auto_repair": True})
        compose = ProductionService._studio_repair_policy({"action": "RECOVER_COMPOSITION_CLOCK", "can_auto_repair": True})

        self.assertEqual(cutout["action"], "NONE")
        self.assertEqual(cutout["error_code"], "LEGACY_CUTOUT_RECORD_RETIRED")
        self.assertEqual(compose["action"], "NONE")
        self.assertEqual(compose["error_code"], "LEGACY_COMFY_COMPOSITION_RETIRED")

    def test_runtime_policy_ignores_persisted_manual_background_strategy(self):
        service = ProductionService.__new__(ProductionService)
        service.repository = SimpleNamespace(read_settings=lambda: {
            "production_policy": {"background_strategy": "manual", "auto_advance": True},
        })

        policy = service.policy()

        self.assertEqual(policy["background_strategy"], "chatgpt_rpa")
        self.assertEqual(policy["retired_background_strategy"], "manual")

    def test_manual_background_wait_is_retired_and_requeued_without_losing_history(self):
        state = {
            "tasks": [{
                "id": "task-manual-background", "status": "WAITING_MANUAL", "current_stage": "background",
                "context": {"production": {
                    "batch_id": "batch-manual-background",
                    "requested_prompt_id": "prompt-1",
                    "waiting": {"reason": "MANUAL_BACKGROUND_REQUIRED", "stage": "background", "prompt_id": "prompt-1"},
                }},
            }],
            "batches": [{
                "id": "batch-manual-background", "status": "PAUSED", "active_task_id": None,
                "items": [{"task_id": "task-manual-background", "status": "WAITING_MANUAL", "stage": "background"}],
            }],
            "stages": [{"task_id": "task-manual-background", "name": "background", "status": "failed", "error": "MANUAL_BACKGROUND_REQUIRED"}],
            "audits": [],
        }

        class Repository:
            def mutate(self, callback):
                return callback(state)

        service = ProductionService.__new__(ProductionService)
        service.repository = Repository()
        resumed = service._retire_manual_background_execution(
            "task-manual-background", "UNIT_TEST_MANUAL_BACKGROUND", batch_id="batch-manual-background"
        )

        task = state["tasks"][0]
        production = task["context"]["production"]
        self.assertTrue(resumed)
        self.assertEqual(task["status"], "QUEUED")
        self.assertEqual(task["current_stage"], "background")
        self.assertNotIn("waiting", production)
        self.assertEqual(production["manual_background_wait_history"][0]["reason"], "MANUAL_BACKGROUND_REQUIRED")
        self.assertEqual(production["retired_manual_background"]["status"], "RETIRED")
        self.assertEqual(state["batches"][0]["status"], "QUEUED")
        self.assertEqual(state["batches"][0]["items"][0]["status"], "QUEUED")
        self.assertEqual(state["stages"][0]["status"], "pending")


if __name__ == "__main__":
    unittest.main()
