"""Failure classification for the production workbench repair control."""

import unittest
import json
from unittest.mock import AsyncMock

from fastapi import HTTPException

from test_real_review import ReviewFixture


class ProductionRepairPlanTests(ReviewFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.prepare("person")

    def set_run(self, **values):
        def save(state):
            state["tasks"][0].update(status="FAILED", current_stage=values.get("stage", "cutout"))
            state["runs"] = [{"id": "repair-run", "task_id": "unit-task", "stage": values.get("stage", "cutout"),
                "provider": values.get("provider", "LegacyComfyUIAdapter"), "status": "failed",
                "error_code": values.get("error_code", "PROCESS_CANCELLED"),
                "error_message": values.get("error_message", "本地渲染被中止")}]
        self.repository.mutate(save)

    async def test_local_process_cancelled_is_safe_new_version_repair(self):
        self.set_run()
        plan = self.production.repair_plan("unit-task")
        self.assertEqual(plan["status"], "READY_TO_REPAIR")
        self.assertTrue(plan["can_auto_repair"])
        self.assertEqual(plan["action"], "RETRY_LOCAL_STAGE")
        self.assertFalse(plan["paid_request"])

    async def test_local_repair_waits_for_another_active_queue(self):
        self.set_run()
        self.repository.mutate(lambda state: state["batches"].append({"id": "active-batch", "status": "RUNNING"}))
        plan = self.production.repair_plan("unit-task")
        self.assertEqual(plan["status"], "WAITING_QUEUE")
        self.assertFalse(plan["can_auto_repair"])

    async def test_background_timeout_waits_for_external_reconciliation(self):
        self.set_run(stage="background", provider="BackgroundRPAAdapter", error_code="LEGACY_STAGE_FAILED",
            error_message="chatgpt_image_timeout: 对话已保留，不自动再次发送提示词")
        plan = self.production.repair_plan("unit-task")
        self.assertEqual(plan["status"], "WAITING_MANUAL")
        self.assertFalse(plan["can_auto_repair"])
        self.assertEqual(plan["action"], "CONFIRM_EXTERNAL")

    async def test_quality_geometry_failure_goes_to_review(self):
        self.set_run(stage="quality", provider="OpenCVCutoutQualityAnalyzer", error_code="QUALITY_GEOMETRY_FAIL",
            error_message="MASK_FLICKER / BBOX_JUMP")
        plan = self.production.repair_plan("unit-task")
        self.assertEqual(plan["status"], "REVIEW_REQUIRED")
        self.assertFalse(plan["can_auto_repair"])
        self.assertEqual(plan["action"], "OPEN_REVIEW")

    async def test_external_reconcile_keeps_unverified_request_manual(self):
        self.set_run(stage="prompt", provider="LegacyPromptAdapter", error_code="STAGE_RESULT_INVALID",
            error_message="外部提示词请求未返回可验证结果")
        result = await self.production.reconcile_failure("unit-task")
        self.assertTrue(result["reconciled"])
        self.assertEqual(result["status"], "WAITING_MANUAL")
        self.assertFalse(result.get("accepted", False))
        self.assertIn("未重发请求", result["message"])
        task = self.repository.state()["tasks"][0]
        self.assertEqual(task["status"], "WAITING_MANUAL")

    async def test_external_reconcile_persists_pending_recovery_while_queue_is_busy(self):
        self.set_run(stage="prompt", provider="LegacyPromptAdapter", error_code="EXTERNAL_TASK_NOT_AUTHORIZED",
            error_message="授权不包含当前任务")
        self.repository.mutate(lambda state: state["batches"].append({"id": "active-batch", "status": "RUNNING", "task_ids": [], "items": []}))
        result = await self.production.reconcile_failure("unit-task")
        self.assertEqual(result["status"], "WAITING_QUEUE")
        self.assertTrue(result["pending_recovery"])
        recovery = self.repository.state()["tasks"][0]["context"]["production"]["external_recovery"]
        self.assertEqual(recovery["status"], "PENDING")
        self.assertEqual(recovery["stage"], "prompt")
        self.assertTrue(recovery["auto_resume"])

    async def test_start_blocks_missing_external_authorization_before_creating_batch(self):
        self.repository.mutate(lambda state: state["tasks"][0].update(status="COLLECTED", current_stage="prompt"))
        with self.assertRaises(HTTPException) as error:
            await self.production.start(["unit-task"], stage="prompt")
        self.assertIn(error.exception.detail["code"], {"EXTERNAL_TASK_NOT_AUTHORIZED", "EXTERNAL_AUTHORIZATION_REQUIRED"})
        self.assertEqual(self.repository.state()["batches"], [])
        self.assertEqual(self.repository.state()["runs"], [])

    async def test_automatic_start_checks_background_dependency_before_prompt_submission(self):
        self.verified_person()
        self.repository.mutate(lambda state: (state["tasks"][0].update(status="COLLECTED", current_stage="prompt"),
                                               state["reviews"][0].update(status="approved")))
        budget = self.production.settings.storage_root / "external_budget"
        budget.mkdir(exist_ok=True)
        (budget / "active.json").write_text(json.dumps({
            "id": "unit-background-preflight", "status": "APPROVED", "task_ids": ["unit-task"],
            "limits": {"prompt": None, "background": None}, "limit_policy": "UNLIMITED_USER_AUTHORIZED"
        }), encoding="utf-8")
        original_check = self.production.readiness.check

        async def readiness(*, refresh=False, stage=None, task_id=None):
            result = await original_check(refresh=refresh, stage=stage, task_id=task_id)
            if stage == "background":
                checks = [{**row, "status": "WAITING_MANUAL", "message": "RPA probe stale"}
                          if row["name"] == "RPA" else row for row in result["checks"]]
                return {**result, "ready": False, "status": "WAITING_MANUAL", "checks": checks}
            return result

        self.production.readiness.check = readiness
        with self.assertRaises(HTTPException) as error:
            await self.production.start(["unit-task"])
        self.assertEqual(error.exception.detail["code"], "PRODUCTION_NOT_READY")
        self.assertIn("RPA", {row["name"] for row in error.exception.detail["checks"]})
        self.assertEqual(self.repository.state()["batches"], [])
        self.assertEqual(self.repository.state()["runs"], [])

    async def test_authorized_external_reconcile_resumes_only_original_stage(self):
        self.set_run(stage="prompt", provider="LegacyPromptAdapter", error_code="EXTERNAL_TASK_NOT_AUTHORIZED",
            error_message="授权不包含当前任务")
        budget = self.production.settings.storage_root / "external_budget"
        budget.mkdir()
        (budget / "active.json").write_text(json.dumps({
            "id": "unit-background-authorization", "status": "APPROVED", "task_ids": ["unit-task"],
            "limits": {"prompt": None, "background": None}, "limit_policy": "UNLIMITED_USER_AUTHORIZED"
        }), encoding="utf-8")
        self.production.continue_task = AsyncMock(return_value={"accepted": True, "batch_id": "unit-batch"})
        result = await self.production.reconcile_failure("unit-task")
        self.assertTrue(result["accepted"])
        self.production.continue_task.assert_awaited_once_with("unit-task", stage="prompt", prompt_id=None, explicit=True)

    async def test_authorized_prompt_recovery_waits_for_future_background_dependency(self):
        self.set_run(stage="prompt", provider="LegacyPromptAdapter", error_code="EXTERNAL_TASK_NOT_AUTHORIZED",
            error_message="授权不包含当前任务")
        budget = self.production.settings.storage_root / "external_budget"
        budget.mkdir(exist_ok=True)
        (budget / "active.json").write_text(json.dumps({
            "id": "unit-background-rpa-wait", "status": "APPROVED", "task_ids": ["unit-task"],
            "limits": {"prompt": None, "background": None}, "limit_policy": "UNLIMITED_USER_AUTHORIZED"
        }), encoding="utf-8")
        original_check = self.production.readiness.check

        async def readiness(*, refresh=False, stage=None, task_id=None):
            result = await original_check(refresh=refresh, stage=stage, task_id=task_id)
            if stage == "background":
                checks = [{**row, "status": "WAITING_MANUAL", "message": "RPA probe stale"}
                          if row["name"] == "RPA" else row for row in result["checks"]]
                return {**result, "ready": False, "status": "WAITING_MANUAL", "checks": checks}
            return result

        self.production.readiness.check = readiness
        self.production.continue_task = AsyncMock(side_effect=AssertionError("prompt must wait for background dependency"))
        result = await self.production.reconcile_failure("unit-task")
        self.assertFalse(result["reconciled"])
        self.assertEqual(result["status"], "WAITING_MANUAL")
        self.assertEqual(result["error_code"], "DEPENDENCY_NOT_READY")
        waiting = self.repository.state()["tasks"][0]["context"]["production"]["waiting"]
        self.assertEqual(waiting["stage"], "background")

    async def test_result_receipt_explains_persistence_placeholder(self):
        root = self.production.settings.storage_root
        run_dir = root / "metadata" / "production" / "shared" / "prompt" / "runs" / "repair-run"
        (run_dir / "logs").mkdir(parents=True)
        (run_dir / "logs" / "stdout.log").write_text("FACTORY_EVENT\n", encoding="utf-8")
        (run_dir / "result.json").write_text(
            '{"status":"WAITING_REVIEW","error_code":"EXTERNAL_TASK_NOT_AUTHORIZED",'
            '"error_message":"授权不包含当前任务"}', encoding="utf-8")
        self.set_run(stage="prompt", provider="LegacyPromptAdapter", error_code="STAGE_RESULT_INVALID",
            error_message="ValidationError")
        self.repository.mutate(lambda state: state["runs"][0].update(stdout_log_path=str(run_dir / "logs" / "stdout.log")))
        plan = self.production.repair_plan("unit-task")
        self.assertEqual(plan["status"], "WAITING_MANUAL")
        self.assertEqual(plan["error_code"], "EXTERNAL_TASK_NOT_AUTHORIZED")
        self.assertEqual(plan["original_error_code"], "STAGE_RESULT_INVALID")
        self.assertIn("task_id", plan["message"])


    async def test_prompt_sync_timeout_matches_history_without_model_retry(self):
        self.set_run(stage="prompt",provider="LegacyPromptAdapter",error_code="TENCENT_SYNC_UNCONFIRMED")
        plan=self.production.repair_plan("unit-task")
        self.assertEqual(plan["known_bug_id"],"BG-PROMPT-SYNC")
        self.assertEqual(plan["action"],"CONFIRM_EXTERNAL")
        self.assertFalse(plan["can_auto_repair"])

    async def test_sync_timeout_stops_blocking_after_bound_background_enters_production(self):
        self.set_run(stage="prompt",provider="LegacyPromptAdapter",error_code="TENCENT_SYNC_UNCONFIRMED")
        def save(state):
            task=state["tasks"][0];task.update(status="WAITING_REVIEW",current_stage="review")
            task["context"]["production"]={"waiting":{"stage":"review"}}
            state["prompts"]=[{"id":f"saved-{n}","task_id":"unit-task","ordinal":n,"status":"READY","processing_run_id":"repair-run"} for n in range(1,21)]
            state["assets"].append({"id":"real-bound-bg","task_id":"unit-task","type":"background",
                "registry_status":"registered","status":"READY","legacy_reference":{"prompt_id":"saved-1"}})
        self.repository.mutate(save)
        self.assertEqual(self.production.repair_plan("unit-task")["status"],"NONE")
        self.repository.mutate(lambda state:next(a for a in state["assets"] if a["id"]=="real-bound-bg")["legacy_reference"].update(prompt_id="foreign-prompt"))
        self.assertEqual(self.production.repair_plan("unit-task")["known_bug_id"],"BG-PROMPT-SYNC")

    async def test_quality_repair_preserves_reviews_and_never_starts_render(self):
        self.set_run(stage="quality",provider="OpenCVCutoutQualityAnalyzer",error_code="QUALITY_GEOMETRY_FAIL")
        before=self.repository.state()
        self.production.start=AsyncMock(side_effect=AssertionError("must not auto approve or rerender"))
        result=await self.production.repair("unit-task")
        self.assertEqual(result["known_bug_id"],"BG-QUALITY-REVIEW")
        self.assertEqual(result["status"],"REVIEW_REQUIRED")
        self.assertEqual(self.repository.state()["reviews"],before["reviews"])
        self.production.start.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
