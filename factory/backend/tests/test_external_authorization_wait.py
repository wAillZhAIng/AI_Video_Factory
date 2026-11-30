"""Isolated authorization-wait scheduler contracts; no paid provider or formal DB."""
import copy
import json
import threading
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

import test_local_background_continuation as local_background
from test_real_review import ReviewFixture


class ExternalAuthorizationWaitTests(ReviewFixture, unittest.IsolatedAsyncioTestCase):
    asyncSetUp = local_background.LocalBackgroundContinuationTests.asyncSetUp
    bind = local_background.LocalBackgroundContinuationTests.bind
    task = local_background.LocalBackgroundContinuationTests.task
    queue = local_background.LocalBackgroundContinuationTests.queue
    register_prompts = local_background.LocalBackgroundContinuationTests.register_prompts
    mocked_pipeline = local_background.LocalBackgroundContinuationTests.mocked_pipeline

    def authorize(self, identifier="original-one-image", limit=1, used=1, family="background", task_ids=None):
        directory = self.production.settings.storage_root / "external_budget"
        directory.mkdir(exist_ok=True)
        approved = {"id": identifier, "status": "APPROVED", "limits": {family: limit},
            "task_ids": task_ids if task_ids is not None else ["unit-task"]}
        if limit is None:
            approved["limit_policy"] = "UNLIMITED_USER_AUTHORIZED"
        (directory / "active.json").write_text(json.dumps(approved))
        (directory / (identifier + ".json")).write_text(json.dumps({"authorization_id": identifier,
            "requests": [{"family": family, "request_key": f"unit-task:{number}", "status": "RESERVED"} for number in range(used)]}))

    def hold(self, prompt_id=None):
        self.production._wait_external("unit-task", "background", {
            "status": "WAITING_REVIEW", "error_code": "EXTERNAL_BUDGET_EXHAUSTED",
            "error_message": "fixture background allowance exhausted"}, prompt_id)

    async def test_prompt_stage_task_scope_matches_worker_and_cannot_unlock_background(self):
        self.bind()
        self.authorize(identifier="stage-scoped",limit=None,used=0,family="prompt",task_ids=["old-task"])
        path=self.production.settings.storage_root/"external_budget/active.json"
        value=json.loads(path.read_text())
        value["limits"]["background"]=1
        value["task_ids_by_family"]={"prompt":["old-task","unit-task"]}
        path.write_text(json.dumps(value))
        self.assertTrue(self.production._external_authorization("unit-task","prompt")["ready"])
        self.assertEqual(self.production._external_authorization("unit-task","background")["error_code"],"EXTERNAL_TASK_NOT_AUTHORIZED")

    async def test_first_budget_failure_stops_remaining_backgrounds_and_preserves_first_approval(self):
        self.bind()
        self.mocked_pipeline()
        self.register_prompts()
        self.authorize()
        self.first_approved = True
        original = {"human_review": "APPROVED", "composition_asset_id": "verified-first", "fingerprint": "first-proof"}
        self.repository.mutate(lambda state: state["tasks"][0]["context"]["production"].update(first_composition=copy.deepcopy(original)))
        generate = self.production._video_stage.side_effect
        async def exhausted(batch_id, task_id, stage, context, prompt=None):
            if stage == "background" and prompt["ordinal"] == 2:
                return {"status": "WAITING_REVIEW", "error_code": "EXTERNAL_BUDGET_EXHAUSTED",
                    "error_message": "fixture budget exhausted"}
            return await generate(batch_id, task_id, stage, context, prompt)
        self.production._video_stage.side_effect = exhausted
        batch_id = await self.queue()
        await self.production._task(batch_id, "unit-task")
        calls = self.production._video_stage.await_args_list
        self.assertEqual([call.kwargs["prompt"]["ordinal"] for call in calls if call.args[2] == "background"], [1, 2])
        self.assertEqual(self.task()["status"], "WAITING_MANUAL")
        self.assertEqual(self.task()["context"]["production"]["waiting"]["reason"], "EXTERNAL_BUDGET_EXHAUSTED")
        self.assertEqual(self.task()["context"]["production"]["first_composition"], original)
        self.assertEqual(len(self.repository.state()["prompts"]), 21)

    async def test_same_authorization_never_creates_new_queue_run_or_quality(self):
        self.bind()
        self.authorize()
        self.hold()
        before = self.repository.state()
        self.production._quality = AsyncMock(side_effect=AssertionError("no repeated quality"))
        for _ in range(3):
            result = await self.production.continue_task("unit-task")
            self.assertFalse(result.get("accepted", False))
            self.assertEqual(result["reason"], "EXTERNAL_BUDGET_EXHAUSTED")
        after = self.repository.state()
        for key in ("batches", "runs", "assets", "reviews", "prompts"):
            self.assertEqual(after[key], before[key])
        self.production._quality.assert_not_awaited()

    async def test_new_unlimited_vision_authorization_cannot_unlock_background(self):
        self.bind()
        self.authorize()
        self.hold()
        self.authorize(identifier="new-collector-only", limit=None, used=0, family="vision",
            task_ids=["collector-a", "collector-b", "collector-c"])
        result = await self.production.continue_task("unit-task")
        self.assertFalse(result.get("accepted", False))
        self.assertEqual(result["reason"], "EXTERNAL_AUTHORIZATION_REQUIRED")
        self.assertEqual(self.repository.state()["batches"], [])
        self.assertEqual(self.repository.state()["runs"], [])
        original = self.production.settings.storage_root / "external_budget/original-one-image.json"
        self.assertEqual(len(json.loads(original.read_text())["requests"]), 1)

    async def test_background_authorization_for_other_task_does_not_unlock(self):
        self.bind()
        self.authorize()
        self.hold()
        self.authorize(identifier="new-wrong-task", limit=20, used=0, task_ids=["not-this-task"])
        result = await self.production.continue_task("unit-task")
        self.assertEqual(result["reason"], "EXTERNAL_TASK_NOT_AUTHORIZED")
        self.assertEqual(self.repository.state()["batches"], [])

    async def test_explicit_new_valid_background_authorization_can_continue_without_resetting_old_ledger(self):
        self.bind()
        self.authorize()
        self.hold()
        original_path = self.production.settings.storage_root / "external_budget/original-one-image.json"
        original = original_path.read_bytes()
        self.authorize(identifier="new-authorized-backgrounds", limit=19, used=0)
        result = await self.production.continue_task("unit-task")
        self.assertTrue(result["accepted"])
        self.assertEqual(original_path.read_bytes(), original)
        self.assertEqual(self.repository.state()["runs"], [])

    async def test_historical_budget_results_are_gated_even_without_old_wait_message(self):
        self.bind()
        self.authorize()
        self.register_prompts()
        prompt = self.production._prompts_for_context(self.task())[1]
        self.repository.mutate(lambda state: state["tasks"][0]["context"]["production"].update(results={
            "background:" + prompt["id"]: {"status": "WAITING_REVIEW", "error_code": "EXTERNAL_BUDGET_EXHAUSTED"}}))
        result = await self.production.continue_task("unit-task")
        self.assertFalse(result.get("accepted", False))
        self.assertEqual(result["reason"], "EXTERNAL_BUDGET_EXHAUSTED")
        self.assertEqual(self.repository.state()["batches"], [])

    async def test_stage_start_cannot_bypass_budget_wait_by_retry_flag(self):
        self.bind()
        self.authorize()
        self.hold()
        for retry in (False, True):
            with self.assertRaises(HTTPException) as error:
                await self.production.start(["unit-task"], retry=retry)
            self.assertEqual(error.exception.detail["code"], "EXTERNAL_BUDGET_EXHAUSTED")
        self.assertEqual(self.repository.state()["batches"], [])

    async def test_dependency_wait_stops_current_background_after02(self):
        self.bind()
        self.mocked_pipeline()
        self.register_prompts()
        self.first_approved = True
        generate = self.production._video_stage.side_effect
        async def missing(batch_id, task_id, stage, context, prompt=None):
            if stage == "background" and prompt["ordinal"] == 2:
                return {"status": "WAITING_MANUAL", "error_code": "DEPENDENCY_NOT_READY", "error_message": "RPA offline"}
            return await generate(batch_id, task_id, stage, context, prompt)
        self.production._video_stage.side_effect = missing
        batch_id = await self.queue()
        await self.production._task(batch_id, "unit-task")
        calls = self.production._video_stage.await_args_list
        self.assertEqual([call.kwargs["prompt"]["ordinal"] for call in calls if call.args[2] == "background"], [1, 2])
        self.assertEqual(self.task()["context"]["production"]["waiting"]["reason"], "DEPENDENCY_NOT_READY")
        self.assertEqual(self.task()["status"], "WAITING_MANUAL")

    async def test_waiting_task_yields_serial_slot_to_independent_next_task(self):
        self.bind()
        self.authorize()
        self.hold()
        baseline = copy.deepcopy(self.task())
        def queued(state):
            second = copy.deepcopy(baseline)
            second.update(id="unit-second", status="QUEUED")
            second["context"]["production"] = {"batch_id": "unit-batch", "requested_stage": "cutout"}
            state["tasks"].append(second)
            state["batches"].append({"id": "unit-batch", "status": "QUEUED", "task_ids": ["unit-task", "unit-second"],
                "items": [{"task_id": "unit-task", "status": "QUEUED", "stage": "background"},
                    {"task_id": "unit-second", "status": "QUEUED", "stage": "cutout"}],
                "active_task_id": None, "summary": {}})
        self.repository.mutate(queued)
        self.production.cancels["unit-batch"] = threading.Event()
        visited = []
        async def execute(batch_id, task_id):
            visited.append(task_id)
            if task_id == "unit-task":
                held = self.production._external_authorization_hold(self.task())
                self.production._wait_external(task_id, held["stage"], held["result"])
            else:
                self.production._task_status(task_id, "COLLECTED", "person")
        self.production._task = AsyncMock(side_effect=execute)
        self.production.hub = type("UnitHub", (), {"broadcast": AsyncMock()})()
        await self.production.run("unit-batch")
        self.assertEqual(visited, ["unit-task", "unit-second"])
        batch = self.repository.state()["batches"][0]
        self.assertEqual(batch["status"], "COMPLETED_WITH_ERRORS")
        self.assertEqual([row["status"] for row in batch["items"]], ["WAITING_MANUAL", "COLLECTED"])

    async def test_unknown_second_background_stops_before_third_without_replacing_person(self):
        self.bind()
        self.mocked_pipeline()
        self.register_prompts()
        self.first_approved = True
        original_person = copy.deepcopy(self.repository.state()["assets"][0])
        generate = self.production._video_stage.side_effect
        async def unknown(batch_id, task_id, stage, context, prompt=None):
            if stage == "background" and prompt["ordinal"] == 2:
                return {"status": "WAITING_REVIEW", "error_code": "UNKNOWN_EXTERNAL_REQUEST",
                    "error_message": "chatgpt_image_timeout: external submission unconfirmed", "retryable": False}
            return await generate(batch_id, task_id, stage, context, prompt)
        self.production._video_stage.side_effect = unknown
        batch_id = await self.queue()
        await self.production._task(batch_id, "unit-task")
        calls = self.production._video_stage.await_args_list
        self.assertEqual([call.kwargs["prompt"]["ordinal"] for call in calls if call.args[2] == "background"], [1, 2])
        self.assertEqual(self.task()["status"], "WAITING_MANUAL")
        self.assertEqual(self.task()["context"]["production"]["waiting"]["reason"], "UNKNOWN_EXTERNAL_REQUEST")
        self.assertEqual(next(row for row in self.repository.state()["assets"] if row["id"] == original_person["id"]), original_person)

    async def test_resume_skips_held_task_and_resumes_independent_queued_task(self):
        self.bind()
        self.authorize()
        self.hold()
        def paused(state):
            second = copy.deepcopy(state["tasks"][0])
            second.update(id="unit-second", status="QUEUED")
            second["context"]["production"] = {"batch_id": "unit-batch", "requested_stage": "cutout"}
            state["tasks"].append(second)
            state["batches"].append({"id": "unit-batch", "status": "PAUSED", "task_ids": ["unit-task", "unit-second"],
                "items": [{"task_id": "unit-task", "status": "WAITING_MANUAL", "stage": "background"},
                    {"task_id": "unit-second", "status": "QUEUED", "stage": "cutout"}],
                "active_task_id": None, "summary": {}})
        self.repository.mutate(paused)
        self.production._environment_restore_plan = lambda *args: {"can_restore": False}
        self.production.source_review = type("UnitSourceReview", (), {"approval_record": lambda *args: None})()
        result = await self.production.control("resume", batch_id="unit-batch")
        self.assertEqual(result["batch_id"], "unit-batch")
        batch = self.repository.state()["batches"][0]
        self.assertEqual(batch["items"][0]["status"], "WAITING_MANUAL")
        self.assertEqual(batch["items"][1]["status"], "QUEUED")
        self.production.launch.assert_awaited_once_with("unit-batch")

    async def test_boot_does_not_refresh_authorization_waits_in_user_paused_batch(self):
        self.bind()
        batch_id = await self.queue()
        self.authorize()
        self.hold()
        def pause(state):
            batch = next(row for row in state["batches"] if row["id"] == batch_id)
            batch.update(status="PAUSED", active_task_id=None)
            batch["items"][0].update(status="WAITING_MANUAL")
        self.repository.mutate(pause)
        before = copy.deepcopy(self.repository.state())
        self.production.recovered_batches = []
        await self.production.recover()
        await self.production.resume_recovered()
        self.assertEqual(self.repository.state(), before)
        self.production.launch.assert_not_awaited()

    async def test_recovery_does_not_requeue_held_approved_task(self):
        self.bind()
        self.authorize()
        self.hold()
        self.repository.mutate(lambda state: state["tasks"][0]["context"]["production"].update(deferred_continue={
            "id": "unit-deferred", "status": "PENDING"}))
        self.production.recovered_batches = []
        self.production.recovered_run_ids = set()
        self.production.recovered_item_ids = set()
        await self.production.resume_recovered()
        self.assertEqual(self.repository.state()["batches"], [])
        self.production.launch.assert_not_awaited()
        self.assertEqual(self.task()["context"]["production"]["deferred_continue"]["status"], "BLOCKED")

    async def test_cached_composition_reuses_verified_quality_without_new_quality_run(self):
        self.bind()
        self.mocked_pipeline()
        self.register_prompts()
        self.first_approved = True
        batch_id = await self.queue()
        await self.production._task(batch_id, "unit-task")
        # Existing output and review identities are preserved; exact-alpha quality
        # proof is supplied only in this isolated contract harness.
        def reviewed(state):
            for prompt in self.production._prompts_for_context(state["tasks"][0]):
                state["reviews"].append({"id": "review-compose-" + prompt["id"], "task_id": "unit-task",
                    "asset_id": "compose-" + prompt["id"], "status": "approved"})
        self.repository.mutate(reviewed)
        self.production._quality.reset_mock()
        with patch.object(self.production, "_saved_person_quality", return_value={"status": "PASS", "id": "unit-quality"}):
            await self.production._task(batch_id, "unit-task")
        self.production._quality.assert_not_awaited()
