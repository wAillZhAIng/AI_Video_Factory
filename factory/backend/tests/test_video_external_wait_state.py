"""Isolated production wait-state contracts; no external requests or formal data."""
import copy
import io
import json
import sys
import threading
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from app.integrations.legacy import video_worker
from app.integrations.legacy.video_adapter import BackgroundRPAAdapter, LegacyPromptAdapter
from test_real_review import ReviewFixture


class VideoExternalWaitStateTests(ReviewFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.prepare("person")
        self.person = self.verified_person()
        self.production.cancels["unit-batch"] = threading.Event()
        self.production._task_checkpoint = AsyncMock()
        self.production._item_update = Mock()
        self.repository.mutate(lambda state: state["stages"].extend(
            {"id": "stage-" + stage, "task_id": "unit-task", "name": stage,
             "status": "pending", "retry_count": 0}
            for stage in ("prompt", "background")))

    async def test_prompt_authorization_wait_preserves_person_and_blocks_repeat(self):
        await self._assert_provider_wait("prompt", LegacyPromptAdapter)

    async def test_background_authorization_wait_preserves_person_and_blocks_repeat(self):
        await self._assert_provider_wait("background", BackgroundRPAAdapter)

    async def _assert_provider_wait(self, stage, adapter_class):
        adapter = adapter_class(self.production.settings.legacy_video_auto_root,
            storage_root=self.production.settings.storage_root)
        adapter.execute = AsyncMock(return_value={"status": "WAITING_REVIEW",
            "error_code": "EXTERNAL_AUTHORIZATION_REQUIRED", "retryable": False,
            "error_message": "isolated provider authorization wait", "assets": [], "prompts": []})
        self.production.providers[stage] = adapter
        self.repository.mutate(lambda state: state["settings"]["production_policy"].update(auto_advance=True))
        before = self.repository.state()
        result = await self.production._video_stage("unit-batch", "unit-task", stage, {})
        self.assertEqual(result["status"], "WAITING_REVIEW")
        self.assertEqual(result["error_code"], "EXTERNAL_AUTHORIZATION_REQUIRED")
        after = self.repository.state()
        for key in ("assets", "reviews", "prompts"):
            self.assertEqual(after[key], before[key])
        self.assertEqual(len(after["runs"]), 1)
        self.assertEqual(after["runs"][0]["status"], "waiting_review")
        self.assertEqual(after["tasks"][0]["status"], "WAITING_MANUAL")
        self.assertEqual(after["tasks"][0]["context"]["production"]["current_person_asset_id"], self.person["id"])
        adapter.execute.assert_awaited_once()
        waiting = after["tasks"][0]["context"]["production"]["waiting"]
        self.assertEqual(waiting["reason"], "EXTERNAL_AUTHORIZATION_REQUIRED")
        self.assertEqual(waiting["stage"], stage)
        repeated = await self.production.continue_task("unit-task")
        self.assertEqual(repeated["status"], "WAITING_MANUAL")
        self.assertEqual(repeated["reason"], "EXTERNAL_AUTHORIZATION_REQUIRED")
        self.assertEqual(self.repository.state()["runs"], after["runs"])
        self.assertEqual(self.repository.state()["assets"], after["assets"])
        adapter.execute.assert_awaited_once()

    async def test_legacy_background_timeout_is_persisted_as_waiting_run(self):
        adapter = BackgroundRPAAdapter(self.production.settings.legacy_video_auto_root,
            storage_root=self.production.settings.storage_root)
        adapter.execute = AsyncMock(return_value={"status": "FAILED", "error_code": "LEGACY_STAGE_FAILED",
            "error_message": "chatgpt_image_timeout: 对话已保留，不自动再次发送提示词", "retryable": False,
            "assets": [], "prompts": [], "metadata": {}})
        self.production.providers["background"] = adapter
        result = await self.production._video_stage("unit-batch", "unit-task", "background", {})
        self.assertEqual(result["status"], "WAITING_REVIEW")
        self.assertEqual(result["error_code"], "UNKNOWN_EXTERNAL_REQUEST")
        run = self.repository.state()["runs"][0]
        self.assertEqual(run["status"], "waiting_review")
        self.assertEqual(run["error_code"], "UNKNOWN_EXTERNAL_REQUEST")
        self.assertEqual(self.repository.state()["tasks"][0]["status"], "WAITING_MANUAL")

    def record(self, status, error_code):
        identifier = "unit-" + error_code.lower()
        self.repository.mutate(lambda state: state["runs"].append({"id": identifier,
            "task_id": "unit-task", "stage": "prompt", "provider": "LegacyPromptAdapter",
            "status": "running", "progress": 0, "logs": []}))
        before = copy.deepcopy(self.repository.state()["assets"])
        self.production._record_result("unit-task", identifier, "prompt",
            {"status": status, "error_code": error_code, "error_message": error_code,
             "retryable": False, "assets": [], "prompts": [], "metadata": {}},
            {"pid": 123, "exit_code": 0}, time.monotonic(), None, {})
        state = self.repository.state()
        self.assertEqual(state["assets"], before)
        return next(row for row in state["runs"] if row["id"] == identifier), state["tasks"][0]

    def test_worker_authorization_wait_is_not_failed_run(self):
        run, task = self.record("WAITING_REVIEW", "EXTERNAL_AUTHORIZATION_REQUIRED")
        self.assertEqual(run["status"], "waiting_review")
        self.assertEqual(run["error_code"], "EXTERNAL_AUTHORIZATION_REQUIRED")
        self.assertEqual(task["status"], "WAITING_REVIEW")
        self.assertEqual(run["exit_code"], 0)

    def test_worker_unknown_external_request_remains_unconfirmed_not_failed(self):
        run, task = self.record("WAITING_REVIEW", "UNKNOWN_EXTERNAL_REQUEST")
        self.assertEqual(run["status"], "waiting_review")
        self.assertEqual(run["error_code"], "UNKNOWN_EXTERNAL_REQUEST")
        self.assertEqual(task["status"], "WAITING_REVIEW")
        self.assertFalse(self.production._local_resume("unit-task"))

    def test_worker_manual_wait_is_not_failed_run(self):
        run, _ = self.record("WAITING_MANUAL", "DEPENDENCY_NOT_READY")
        self.assertEqual(run["status"], "waiting_review")

    def test_ready_prompt_set_is_reusable_without_another_authorization(self):
        def saved(state):
            task = state["tasks"][0]
            task["context"]["production"].update(results={"prompt": {
                "status": "WAITING_REVIEW", "error_code": "EXTERNAL_AUTHORIZATION_REQUIRED"}})
            state["prompts"] = [{"id": "saved-prompt-" + str(ordinal), "task_id": task["id"],
                "ordinal": ordinal, "status": "READY"} for ordinal in range(1, 21)]
        self.repository.mutate(saved)
        before = self.repository.state()
        self.assertIsNone(self.production._external_authorization_hold(before["tasks"][0]))
        self.assertEqual(self.repository.state(), before)

    def test_worker_task_outside_authorization_is_a_wait_not_legacy_failure(self):
        result = self.worker_error("EXTERNAL_TASK_NOT_AUTHORIZED")
        self.assertIn(result["status"], {"WAITING_REVIEW", "WAITING_MANUAL"})
        self.assertEqual(result["error_code"], "EXTERNAL_TASK_NOT_AUTHORIZED")
        self.assertFalse(result["retryable"])

    def test_chatgpt_image_timeout_never_claims_failed_or_verified_submission(self):
        result = self.worker_error("chatgpt_image_timeout: 对话已保留，不自动再次发送提示词")
        self.assertEqual(result["status"], "WAITING_REVIEW")
        self.assertEqual(result["error_code"], "UNKNOWN_EXTERNAL_REQUEST")
        self.assertFalse(result["retryable"])
        self.assertEqual(result["assets"], [])

    def test_legacy_external_failure_is_normalized_before_run_is_recorded(self):
        from app.integrations.production_service import ProductionService

        cases = (
            ("background", "chatgpt_image_timeout: 对话已保留，不自动再次发送提示词", "UNKNOWN_EXTERNAL_REQUEST"),
            ("background", "FACTORY_RPA_IMAGE_IDENTITY_UNCONFIRMED: 已打开其它图片查看器", "BACKGROUND_IMAGE_IDENTITY_UNCONFIRMED"),
            ("background", "chatgpt_control_not_unique:download:0", "BACKGROUND_DOWNLOAD_PENDING"),
        )
        for stage, message, code in cases:
            result = ProductionService._normalize_external_result(stage, {
                "status": "FAILED", "error_code": "LEGACY_STAGE_FAILED", "error_message": message,
                "retryable": False, "assets": [], "prompts": [], "metadata": {},
            })
            self.assertEqual(result["status"], "WAITING_REVIEW")
            self.assertEqual(result["error_code"], code)
            self.assertEqual(result["external_original_error_code"], "LEGACY_STAGE_FAILED")

    def test_local_background_failure_is_still_terminal(self):
        from app.integrations.production_service import ProductionService

        result = ProductionService._normalize_external_result("background", {
            "status": "FAILED", "error_code": "BACKGROUND_OUTPUT_NOT_FOUND",
            "error_message": "background_output_not_found", "retryable": False,
            "assets": [], "prompts": [], "metadata": {},
        })
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(result["error_code"], "BACKGROUND_OUTPUT_NOT_FOUND")

    def worker_error(self, message):
        root = self.production.settings.storage_root
        input_path, result_path = root / "context.json", root / "result.json"
        input_path.write_text(json.dumps({"task_id": "unit-task", "context_id": "unit-context"}))
        argv = ["video_worker.py", "--legacy-root", str(root), "--stage", "prompt",
            "--context", str(input_path), "--result", str(result_path), "--directory", str(root)]
        with patch.object(sys, "argv", argv), patch.object(video_worker, "load_legacy", return_value={}), \
                patch.object(video_worker, "execute_stage", side_effect=RuntimeError(message)), \
                patch.object(sys, "stdout", io.StringIO()), patch.object(sys, "stderr", io.StringIO()):
            self.assertEqual(video_worker.main(), 2)
        return json.loads(result_path.read_text())

    def test_actual_provider_failure_is_still_failed(self):
        run, task = self.record("FAILED", "LEGACY_STAGE_FAILED")
        self.assertEqual(run["status"], "failed")
        self.assertEqual(task["status"], "FAILED")


if __name__ == "__main__":
    unittest.main()
