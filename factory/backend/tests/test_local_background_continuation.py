"""Isolated local-source continuation contracts; never proof of real AI or RPA."""
import copy
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi import HTTPException

from app.domain import find
from app.integrations.asset_registry import file_hash
from app.integrations.production_contracts import ProductionContext
from test_real_review import ReviewFixture


class LocalBackgroundContinuationTests(ReviewFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.prepare("person")
        self.person = self.verified_person()
        self.image = self.production.settings.storage_root / "product.png"
        self.image.write_bytes(b"isolated product-image identity fixture")
        def local(state):
            task = state["tasks"][0]
            task["collector_result"] = {}
            task["country"] = "未分类"
            task["keyword"] = "explicit original upload title"
            task["context"]["task_context"] = {"task_id": task["id"], "project_id": task["project_id"],
                "country": "未分类", "keyword": task["keyword"], "product_id": "placeholder",
                "product_images": [], "source_document": "local_upload", "source_row": 0, "context_id": "unit-context"}
            source = next(row for row in state["assets"] if row["type"] == "source")
            source.update(source_system="FactoryLocalUpload")
            source["legacy_reference"]["full_decode_verified"] = True
            task["context"]["local_cutout"] = {"full_decode_verified": True,
                "source_asset_id": source["id"], "sha256": source["sha256"], "status": "SOURCE_READY"}
            task["context"]["production"]["waiting"] = {"reason": "LOCAL_PERSON_REVIEW_REQUIRED"}
            state["settings"]["production_policy"] = {}
            state["products"] = [{"id": "real-product", "country": "MX", "status": "active", "image": str(self.image)}]
            state["assets"][0].update(status="approved")
            state["reviews"][0].update(status="approved")
            state["assets"][0]["legacy_reference"]["factory_fingerprint"] = self.production._fingerprint(task, "person")
        self.repository.mutate(local)
        self.person = self.repository.state()["assets"][0]
        self.production.collector = SimpleNamespace(queue=AsyncMock(side_effect=AssertionError("no collector")),
            expand_search=AsyncMock(side_effect=AssertionError("no search")))
        self.production.vidbee = SimpleNamespace(verify=AsyncMock(side_effect=AssertionError("no download")))
        self.production.launch = AsyncMock()

    def task(self):
        return self.repository.state()["tasks"][0]

    def bind(self):
        self.repository.mutate(lambda state: state["tasks"][0]["context"]["local_cutout"].update(
            background_context={"country": "MX", "keyword": "explicit product keyword", "product_id": "real-product",
                "product_images": [str(self.image)], "product_image_hashes": [file_hash(self.image)], "saved_at": "fixture"}))

    async def queue(self):
        result = await self.production.continue_task("unit-task")
        self.assertTrue(result["accepted"], result)
        self.production.cancels[result["batch_id"]] = threading.Event()
        return result["batch_id"]

    async def test_approved_local_without_context_reports_missing_product_not_false_review(self):
        before = self.repository.state()
        result = await self.production.continue_task("unit-task")
        state = self.repository.state()
        self.assertEqual(result["reason"], "LOCAL_BACKGROUND_CONTEXT_REQUIRED")
        self.assertEqual(state["tasks"][0]["status"], "WAITING_MANUAL")
        self.assertEqual(state["tasks"][0]["current_stage"], "prompt")
        self.assertEqual(state["tasks"][0]["context"]["production"]["waiting"]["reason"], result["reason"])
        for key in ("assets", "reviews", "runs", "batches", "prompts"):
            self.assertEqual(state[key], before[key])
        self.assertEqual(state["reviews"][0]["status"], "approved")
        self.production.collector.queue.assert_not_awaited()

    async def test_approval_callback_with_context_enqueues_same_task_and_clears_wait(self):
        self.bind()
        self.repository.mutate(lambda state: state["reviews"][0].update(status="pending"))
        before = copy.deepcopy(self.task()["context"]["task_context"])
        person_fingerprint = self.production._fingerprint(self.task(), "person")
        result = await self.review.action("approve", "unit-review-v1", {})
        self.assertTrue(result["accepted"], result)
        task = self.task()
        self.assertEqual(task["context"]["task_context"], before)
        self.assertEqual(self.production._fingerprint(task, "person"), person_fingerprint)
        self.assertEqual(task["collector_result"], {})
        self.assertEqual(task["context"]["production"]["requested_stage"], None)
        self.assertNotIn("waiting", task["context"]["production"])
        self.assertEqual(task["context"]["local_cutout"]["status"], "PERSON_READY")
        self.assertEqual(len(self.repository.state()["tasks"]), 1)

    async def test_repeat_continue_reuses_serial_batch_and_does_not_duplicate_item(self):
        self.bind()
        first = await self.production.continue_task("unit-task")
        second = await self.production.continue_task("unit-task")
        state = self.repository.state()
        self.assertEqual(first["batch_id"], second["batch_id"])
        self.assertEqual(len(state["batches"]), 1)
        self.assertEqual(len(state["batches"][0]["items"]), 1)
        self.assertEqual(state["runs"], [])

    async def test_cancel_reject_skip_or_pause_does_not_enqueue_or_overwrite_history(self):
        self.bind()
        baseline = copy.deepcopy(self.repository.state())
        for status in ("CANCELLED", "REJECTED", "SKIPPED", "PAUSED"):
            with self.subTest(status=status):
                self.repository.value = copy.deepcopy(baseline)
                self.repository.mutate(lambda state: state["tasks"][0].update(status=status))
                before = self.repository.state()
                result = await self.production.continue_task("unit-task")
                self.assertFalse(result.get("accepted", False))
                self.assertEqual(self.repository.state(), before)

    async def test_unknown_external_request_is_not_resubmitted(self):
        self.bind()
        self.repository.mutate(lambda state: state["runs"].append({"id": "unknown", "task_id": "unit-task",
            "stage": "background", "provider": "BackgroundRPAAdapter", "status": "waiting_review",
            "error_code": "UNKNOWN_EXTERNAL_REQUEST"}))
        result = await self.production.continue_task("unit-task")
        self.assertFalse(result.get("accepted", False))
        state = self.repository.state()
        self.assertEqual(state["batches"], [])
        self.assertEqual(len(state["runs"]), 1)
        self.assertEqual(self.task()["context"]["production"]["waiting"]["reason"], "UNKNOWN_EXTERNAL_REQUEST")

    async def test_auto_advance_disabled_respects_policy(self):
        self.bind()
        self.repository.mutate(lambda state: state["settings"]["production_policy"].update(auto_advance=False))
        before = self.repository.state()
        result = await self.production.continue_task("unit-task")
        self.assertFalse(result.get("accepted", False))
        self.assertEqual(self.repository.state(), before)

    async def test_active_run_does_not_queue_duplicate(self):
        self.bind()
        self.repository.mutate(lambda state: state["runs"].append({"id": "active", "task_id": "unit-task",
            "provider": "LegacyComposeAdapter", "stage": "compose", "status": "running"}))
        before = self.repository.state()
        result = await self.production.continue_task("unit-task")
        self.assertFalse(result.get("accepted", False))
        self.assertEqual(self.repository.state(), before)

    async def test_changed_source_proof_holds_before_paid_stages(self):
        self.bind()
        source = next(row for row in self.repository.state()["assets"] if row["type"] == "source")
        Path(source["storage_path"]).write_bytes(b"changed fixture source")
        result = await self.production.continue_task("unit-task")
        self.assertEqual(result["reason"], "LOCAL_PERSON_EVIDENCE_INVALID")
        with self.assertRaises(HTTPException) as error:
            await self.production._saved_context(self.task())
        self.assertEqual(error.exception.detail, "SOURCE_VIDEO_HASH_CHANGED")
        self.assertEqual(self.repository.state()["batches"], [])
        self.assertEqual(self.repository.state()["runs"], [])

    async def test_product_country_mismatch_or_missing_reference_requires_real_context(self):
        self.bind()
        self.repository.mutate(lambda state: state["tasks"][0]["context"]["local_cutout"]["background_context"].update(country="FR"))
        result = await self.production.continue_task("unit-task")
        self.assertEqual(result["reason"], "LOCAL_BACKGROUND_CONTEXT_REQUIRED")
        self.bind()
        self.image.unlink()
        result = await self.production.continue_task("unit-task")
        self.assertEqual(result["reason"], "LOCAL_BACKGROUND_CONTEXT_REQUIRED")
        self.assertEqual(self.repository.state()["batches"], [])

    def register_prompts(self, identity="fixture"):
        for ordinal in range(1, 21):
            self.production._register_prompt(self.task(), {"id": f"BG{ordinal:02d}", "prompt": f"fixture scene {ordinal}",
                "negative_prompt": "fixture exclusions", "cache_identity": identity, "status": "READY"}, "unit-prompt-run")

    async def test_next_stage_tracks_context_scoped_prompts_not_always_quality(self):
        self.bind()
        self.assertEqual(self.production.next_stage(self.task()), "prompt")
        self.register_prompts()
        self.assertEqual(self.production.next_stage(self.task()), "background")
        self.repository.mutate(lambda state: state["tasks"][0]["context"]["local_cutout"]["background_context"].update(keyword="other explicit keyword"))
        self.assertEqual(self.production.next_stage(self.task()), "prompt")

    async def test_context_or_image_change_invalidates_background_not_person_identity(self):
        self.bind()
        initial = self.task()
        person_fp = self.production._fingerprint(initial, "person")
        background_fp = self.production._fingerprint(initial, "background")
        original_prompt_count = len(self.repository.state()["prompts"])
        self.register_prompts()
        self.assertEqual(len(self.production._prompts_for_context(self.task())), 20)
        self.image.write_bytes(b"changed isolated product identity")
        self.assertEqual(self.production._fingerprint(self.task(), "person"), person_fp)
        self.assertNotEqual(self.production._fingerprint(self.task(), "background"), background_fp)
        self.assertEqual(self.production._prompts_for_context(self.task()), [])
        self.assertEqual(len(self.repository.state()["prompts"]), original_prompt_count + 20)

    async def test_rejected_current_person_never_advances(self):
        self.bind()
        self.repository.mutate(lambda state: state["reviews"][0].update(status="rejected"))
        before = self.repository.state()
        result = await self.production.continue_task("unit-task")
        self.assertEqual(result["reason"], "LOCAL_PERSON_REVIEW_REQUIRED")
        self.assertEqual(self.repository.state(), before)

    def mocked_pipeline(self):
        assets = {}
        original_asset = self.production._asset
        self.first_approved = False
        self.received_contexts = []
        def select(task_id, kind, prompt_id=None, **kwargs):
            return assets.get((kind, prompt_id)) if kind in {"background", "compose"} else original_asset(task_id, kind, prompt_id, **kwargs)
        async def execute(batch_id, task_id, stage, context, prompt=None):
            self.received_contexts.append((stage, copy.deepcopy(context)))
            if stage == "prompt":
                self.register_prompts()
            else:
                assets[(stage, prompt["id"])] = {"id": stage + "-" + prompt["id"], "task_id": task_id, "type": stage}
            return {"status": "READY"}
        self.production._asset = select
        self.production._video_stage = AsyncMock(side_effect=execute)
        self.production._quality = AsyncMock(return_value={"status": "PASS"})
        self.production._first_composition_checkpoint = Mock()
        self.production._first_review_approved = Mock(side_effect=lambda *args: self.first_approved)
        return assets

    async def test_automatic_local_pipeline_runs_prompt_background_compose_once_then_first_review(self):
        self.bind()
        self.mocked_pipeline()
        immutable_context = copy.deepcopy(self.task()["context"]["task_context"])
        batch_id = await self.queue()
        await self.production._task(batch_id, "unit-task")
        calls = self.production._video_stage.await_args_list
        self.assertEqual([call.args[2] for call in calls], ["prompt", "background", "compose"])
        self.assertEqual(calls[1].kwargs["prompt"]["ordinal"], 1)
        self.assertEqual(calls[2].args[3]["person_asset"]["id"], self.person["id"])
        self.assertEqual(self.task()["context"]["production"]["waiting"]["reason"], "FIRST_COMPOSITION_REVIEW_REQUIRED")
        self.assertEqual(self.task()["context"]["task_context"], immutable_context)
        for stage, context in self.received_contexts:
            self.assertEqual(context["country"], "MX")
            self.assertEqual(context["keyword"], "explicit product keyword")
            self.assertEqual(context["product_images"], [str(self.image)])
            ProductionContext.model_validate(context)
        self.production.collector.queue.assert_not_awaited()
        self.production.collector.expand_search.assert_not_awaited()
        self.production.vidbee.verify.assert_not_awaited()

    async def test_first_approval_auto_expands_same_person_without_prompt_or_cutout_repeat(self):
        self.bind()
        self.mocked_pipeline()
        batch_id = await self.queue()
        await self.production._task(batch_id, "unit-task")
        self.production._video_stage.reset_mock()
        self.first_approved = True
        await self.production.continue_task("unit-task")
        await self.production._task(batch_id, "unit-task")
        calls = self.production._video_stage.await_args_list
        self.assertEqual([call.args[2] for call in calls].count("background"), 19)
        self.assertEqual([call.args[2] for call in calls].count("compose"), 19)
        self.assertNotIn("prompt", [call.args[2] for call in calls])
        self.assertNotIn("cutout", [call.args[2] for call in calls])
        self.assertEqual({call.args[3]["person_asset"]["id"] for call in calls if call.args[2] == "compose"}, {self.person["id"]})
        self.assertEqual({call.kwargs["prompt"]["ordinal"] for call in calls}, set(range(2, 21)))

    async def test_missing_background_file_result_never_creates_composition(self):
        self.bind()
        self.mocked_pipeline()
        self.register_prompts()
        self.production._video_stage = AsyncMock(return_value={"status": "FAILED", "error_code": "BACKGROUND_FAILED"})
        batch_id = await self.queue()
        await self.production._task(batch_id, "unit-task")
        self.assertEqual([call.args[2] for call in self.production._video_stage.await_args_list], ["background"])
        self.assertEqual(self.task()["context"]["production"]["first_composition"]["status"], "BLOCKED")
        self.production._quality.assert_not_awaited()

    async def test_failed_background02_does_not_stop03_to20_or_recutout(self):
        self.bind()
        self.mocked_pipeline()
        self.register_prompts()
        self.first_approved = True
        generate = self.production._video_stage.side_effect
        async def one_failure(batch_id, task_id, stage, context, prompt=None):
            if stage == "background" and prompt["ordinal"] == 2:
                return {"status": "FAILED", "error_code": "BACKGROUND_FAILED"}
            return await generate(batch_id, task_id, stage, context, prompt)
        self.production._video_stage.side_effect = one_failure
        batch_id = await self.queue()
        await self.production._task(batch_id, "unit-task")
        calls = self.production._video_stage.await_args_list
        self.assertEqual({call.kwargs["prompt"]["ordinal"] for call in calls if call.args[2] == "background"}, set(range(1, 21)))
        self.assertEqual({call.kwargs["prompt"]["ordinal"] for call in calls if call.args[2] == "compose"}, set(range(1, 21)) - {2})
        self.assertNotIn("cutout", [call.args[2] for call in calls])

    async def test_unknown_background02_holds_without_requesting03(self):
        self.bind()
        self.mocked_pipeline()
        self.register_prompts()
        self.first_approved = True
        generate = self.production._video_stage.side_effect
        async def one_unknown(batch_id, task_id, stage, context, prompt=None):
            if stage == "background" and prompt["ordinal"] == 2:
                return {"status": "WAITING_MANUAL", "error_code": "UNKNOWN_EXTERNAL_REQUEST"}
            return await generate(batch_id, task_id, stage, context, prompt)
        self.production._video_stage.side_effect = one_unknown
        batch_id = await self.queue()
        await self.production._task(batch_id, "unit-task")
        calls = self.production._video_stage.await_args_list
        self.assertEqual([call.kwargs["prompt"]["ordinal"] for call in calls if call.args[2] == "background"], [1, 2])
        self.assertEqual(self.task()["context"]["production"]["waiting"]["reason"], "UNKNOWN_EXTERNAL_REQUEST")
        self.assertEqual(self.task()["status"], "WAITING_MANUAL")
