import copy
import hashlib
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import Settings
from app.domain import find
from app.integrations.collector_service import CollectorService
from app.integrations.external_budget import ExternalBudgetExceeded, inherit_collector_authorization, reserve
from app.integrations.input_routes import create_input_router
from app.repository import StateRepository
from tests.test_real_collector import RULES


class DiscoveryEvidenceAdapter:
    def __init__(self, storage):
        self.storage = storage
        self.calls = 0

    async def discover(self, context, on_event, cancel_event, run_id):
        self.calls += 1
        result = {"task_id": context["task_id"], "country": context["country"], "keyword": context["keyword"],
            "context_id": context["context_id"], "status": "READY", "error_code": "", "paid_requests": 0,
            "download_submission_count": 0, "hits": [{"video_id": str(value), "url": f"https://www.tiktok.com/@fixture/video/{value}"}
                for value in (401, 402, 403)]}
        directory = self.storage / "projects" / context["project_id"] / "tasks" / context["task_id"] / "metadata" / run_id
        directory.mkdir(parents=True)
        path = directory / "collector-discovery.json"
        path.write_text(json.dumps(result), encoding="utf-8")
        return {**result, "result_path": str(path), "_process": {"pid": 4321, "exit_code": 0}}


class CollectorBudgetLineageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.settings = Settings(app_mode="integration", integration_dry_run=False, storage_root=self.root / "storage",
            database_url="sqlite:///" + str(self.root / "isolated.db"))
        self.repository = StateRepository(self.settings.database_url, Path(__file__).parents[1] / "app/seed.json", app_mode="integration")
        async def broadcast(_event):
            pass
        self.adapter = DiscoveryEvidenceAdapter(self.settings.storage_root)
        self.service = CollectorService(self.repository, SimpleNamespace(broadcast=broadcast), self.settings, self.adapter)
        self.rules_patch = patch("app.integrations.collector_service.read_production_rules", return_value=RULES)
        self.rules_patch.start()
        self.task_id = (await self.service.create({"country": "墨西哥", "keyword": "fixture product",
            "product_images": [str(self.settings.storage_root / "reference.jpg")], "source_document": "manual", "source_row": 3}))["task_id"]
        self.directory = self.settings.storage_root / "external_budget"
        self.directory.mkdir(parents=True)
        self.authorization = self.directory / "active.json"
        self.approve()

    async def asyncTearDown(self):
        self.rules_patch.stop()
        self.repository.engine.dispose()
        self.temporary.cleanup()

    def approve(self, **overrides):
        value = {"id": "isolated-vision", "status": "APPROVED", "limits": {"vision": None},
            "limit_policy": "UNLIMITED_USER_AUTHORIZED", "task_ids": [self.task_id], "root_task_ids": [self.task_id]}
        value.update(overrides)
        self.authorization.write_text(json.dumps(value), encoding="utf-8")
        return value

    async def state_without_derived_scope(self):
        expanded = await self.service.expand_search(self.task_id)
        self.approve()
        return self.repository.state(), expanded

    async def test_discovery_persists_before_scope_then_children_reserve_vision_only(self):
        expanded = await self.service.expand_search(self.task_id)
        self.assertEqual(len(expanded["task_ids"]), 3)
        state = self.repository.state()
        self.assertEqual(find(state, "runs", expanded["run_id"])["status"], "success")
        saved = json.loads(self.authorization.read_text())
        self.assertEqual(set(saved["task_ids"]), set(expanded["task_ids"]))
        self.assertEqual(saved["root_task_ids"], [self.task_id])
        self.assertEqual(saved["limits"], {"vision": None})
        self.assertEqual(len(saved["derived_task_scopes"]), 2)
        for entry in saved["derived_task_scopes"]:
            self.assertEqual(entry["root_task_id"], self.task_id)
            self.assertEqual(entry["discovery_run_id"], expanded["run_id"])
            self.assertEqual(entry["family"], "vision")
            self.assertEqual(entry["source_id"], "tiktok:" + entry["video_id"])
            context = find(state, "tasks", entry["task_id"])["context"]["task_context"]
            self.assertEqual(entry["context_sha256"], hashlib.sha256(json.dumps(context, ensure_ascii=False, sort_keys=True).encode()).hexdigest())
            for number in range(8):
                reserve(self.settings.storage_root, "vision", entry["task_id"] + f":isolated-request-{number}")
            for family in ("prompt", "background", "wan", "publish"):
                with self.assertRaisesRegex(ExternalBudgetExceeded, "EXTERNAL_AUTHORIZATION_REQUIRED"):
                    reserve(self.settings.storage_root, family, entry["task_id"] + ":isolated-request")
        self.assertEqual(find(state, "tasks", self.task_id)["context"]["collection_authorization"]["status"], "READY")
        self.assertFalse(state["assets"])
        self.assertFalse(state["reviews"])

    async def test_ready_search_resume_derives_scope_without_search_or_ledger_reset(self):
        state, expanded = await self.state_without_derived_scope()
        child = expanded["task_ids"][1]
        with self.assertRaisesRegex(ExternalBudgetExceeded, "EXTERNAL_TASK_NOT_AUTHORIZED"):
            reserve(self.settings.storage_root, "vision", child + ":not-sent")
        ledger = self.directory / "prior-approval.json"
        ledger.write_text(json.dumps({"requests": [{"family": "vision", "request_key": child + ":successful-request"}]}))
        ledger_bytes = ledger.read_bytes()
        resumed = await self.service.expand_search(self.task_id)
        self.assertTrue(resumed["reused"])
        self.assertEqual(self.adapter.calls, 1)
        self.assertEqual(resumed["task_ids"], expanded["task_ids"])
        self.assertEqual(ledger.read_bytes(), ledger_bytes)
        with self.assertRaisesRegex(ExternalBudgetExceeded, "UNKNOWN_EXTERNAL_REQUEST"):
            reserve(self.settings.storage_root, "vision", child + ":successful-request")
        before = self.authorization.read_bytes()
        result = inherit_collector_authorization(self.settings.storage_root, state, self.task_id)
        self.assertFalse(result["changed"])
        self.assertEqual(self.authorization.read_bytes(), before)

    async def test_bound_video_queue_restores_scope_without_reentering_discovery(self):
        state, expanded = await self.state_without_derived_scope()
        child_id = expanded["task_ids"][1]
        self.assertTrue(find(state, "tasks", child_id)["context"]["task_context"]["video_id"])
        self.adapter.dry_run = lambda _context: {"ok": True, "checks": []}
        original_result = Path(expanded["result_path"]).read_bytes()
        original_ledger = self.directory / "preserved-approval.json"
        original_ledger.write_text(json.dumps({"requests": [{"family": "vision", "request_key": "unrelated:prior-success"}]}))
        ledger_bytes = original_ledger.read_bytes()
        queued = await self.service.queue(child_id)
        self.assertEqual(queued["status"], "queued")
        self.assertEqual(self.adapter.calls, 1)
        self.assertEqual(Path(expanded["result_path"]).read_bytes(), original_result)
        self.assertEqual(original_ledger.read_bytes(), ledger_bytes)
        authorization = json.loads(self.authorization.read_text())
        self.assertIn(child_id, authorization["task_ids"])
        self.assertEqual(len(authorization["derived_task_scopes"]), 2)
        self.assertFalse((self.directory / "isolated-vision.json").exists())

    async def test_resume_authorization_previews_verified_child_without_writing(self):
        state, expanded = await self.state_without_derived_scope()
        child_id = expanded["task_ids"][1]
        before = self.authorization.read_bytes()
        (self.directory / "ledger.lock").unlink()
        app = FastAPI()
        app.include_router(create_input_router(self.service, self.settings))
        with TestClient(app) as client:
            url = "/api/collector/authorization"
            direct = client.get(url, params={"task_id": child_id}).json()
            resumed = client.get(url, params={"task_id": child_id, "include_discovery_scope": True}).json()
            self.assertEqual(client.get(url, params={"include_discovery_scope": True}).status_code, 422)
        self.assertEqual(direct["error_code"], "EXTERNAL_TASK_NOT_AUTHORIZED")
        self.assertTrue(resumed["ready"])
        self.assertEqual(resumed["task_id"], child_id)
        self.assertEqual(resumed["sha256"], direct["sha256"])
        self.assertEqual(resumed["paid_requests_submitted"], 0)
        self.assertEqual(self.authorization.read_bytes(), before)
        self.assertFalse((self.directory / "ledger.lock").exists())
        self.assertEqual(self.repository.state(), state)
        self.assertEqual(self.adapter.calls, 1)

    async def test_resume_authorization_checks_exhaustion_and_effective_family_scope(self):
        _state, expanded = await self.state_without_derived_scope()
        child_id = expanded["task_ids"][1]
        self.approve(limits={"vision": 1})
        reserve(self.settings.storage_root, "vision", self.task_id + ":spent", collector=True)
        result = self.service.resume_authorization(child_id)
        self.assertEqual(result["error_code"], "EXTERNAL_BUDGET_EXHAUSTED")
        self.assertEqual(result["task_id"], child_id)
        self.assertEqual(result["remaining"], 0)

        # The runtime inherits into task_ids only. An explicit family list still wins.
        self.approve(task_ids_by_family={"vision": [self.task_id]})
        result = self.service.resume_authorization(child_id)
        self.assertEqual(result, self.service.authorization(child_id))

    async def test_resume_authorization_rejects_changed_lineage_or_authorization(self):
        _state, expanded = await self.state_without_derived_scope()
        child_id = expanded["task_ids"][1]
        authorization = self.service.authorization

        def changed_before_root(task_id):
            if task_id == self.task_id:
                self.approve(approved_at="changed permit with same id")
            return authorization(task_id)

        with patch.object(self.service, "authorization", side_effect=changed_before_root):
            result = self.service.resume_authorization(child_id)
        self.assertEqual(result["error_code"], "EXTERNAL_TASK_NOT_AUTHORIZED")

        self.approve()
        self.repository.mutate(lambda state: find(state, "tasks", child_id)["context"]["collection_source"].update(ordinal=999))
        self.assertEqual(self.service.resume_authorization(child_id), self.service.authorization(child_id))

    async def test_matching_keyword_context_is_not_an_authorized_parent(self):
        state, _expanded = await self.state_without_derived_scope()
        self.approve(root_task_ids=["unrelated-root"], task_ids=[self.task_id, "unrelated-root"])
        before = self.authorization.read_bytes()
        result = inherit_collector_authorization(self.settings.storage_root, state, self.task_id)
        self.assertEqual(result["status"], "NOT_AUTHORIZED")
        self.assertEqual(self.authorization.read_bytes(), before)

    async def test_mixed_prompt_background_approval_never_extends_its_scope(self):
        state, expanded = await self.state_without_derived_scope()
        self.approve(limits={"vision": None, "prompt": 1, "background": 1})
        result = inherit_collector_authorization(self.settings.storage_root, state, self.task_id)
        self.assertEqual(result["status"], "NOT_AUTHORIZED")
        saved = json.loads(self.authorization.read_text())
        self.assertEqual(saved["task_ids"], [self.task_id])
        with self.assertRaisesRegex(ExternalBudgetExceeded, "EXTERNAL_TASK_NOT_AUTHORIZED"):
            reserve(self.settings.storage_root, "background", expanded["task_ids"][1] + ":BG01")

    async def test_context_tampering_fails_closed_before_any_child_scope_write(self):
        original, expanded = await self.state_without_derived_scope()
        child_id = expanded["task_ids"][1]
        for key, value in {"country": "法国", "keyword": "other", "product_id": "other", "product_images": ["other.jpg"],
            "project_id": "other", "source_document": "other", "source_row": 9, "context_id": "other",
            "factory_rules": {"different": True}, "task_id": "other", "video_url": "https://www.tiktok.com/@fixture/video/999"}.items():
            with self.subTest(key=key):
                state = copy.deepcopy(original)
                find(state, "tasks", child_id)["context"]["task_context"][key] = value
                before = self.authorization.read_bytes()
                with self.assertRaises(ExternalBudgetExceeded):
                    inherit_collector_authorization(self.settings.storage_root, state, self.task_id)
                self.assertEqual(self.authorization.read_bytes(), before)

    async def test_discovery_run_status_and_owner_are_required(self):
        original, expanded = await self.state_without_derived_scope()
        for key, value in {"status": "running", "task_id": "other", "provider": "LegacyCollectorAdapter", "stage": "compose",
            "exit_code": 1, "pid": None, "finished_at": None}.items():
            with self.subTest(key=key):
                state = copy.deepcopy(original)
                find(state, "runs", expanded["run_id"])[key] = value
                with self.assertRaisesRegex(ExternalBudgetExceeded, "COLLECTOR_AUTHORIZATION_RUN_INVALID"):
                    inherit_collector_authorization(self.settings.storage_root, state, self.task_id)
                self.assertEqual(json.loads(self.authorization.read_text())["task_ids"], [self.task_id])

    async def test_source_parent_and_binding_and_canonical_identity_are_required(self):
        original, expanded = await self.state_without_derived_scope()
        child_id = expanded["task_ids"][1]
        mutations = [
            lambda state: find(state, "tasks", child_id)["context"]["collection_source"].update(root_task_id="other"),
            lambda state: find(state, "tasks", child_id)["context"]["collection_source"].update(discovery_run_id="other"),
            lambda state: find(state, "tasks", child_id)["context"]["collection_source"].update(source_id="tiktok:999"),
            lambda state: find(state, "tasks", child_id)["context"]["collection_source"].update(ordinal=999),
            lambda state: find(state, "tasks", child_id)["context"]["collection_identity"].update(status="DUPLICATE_SKIPPED"),
            lambda state: next(row for row in state["collection_identities"] if row["canonical_task_id"] == child_id).update(canonical_task_id="other"),
            lambda state: next(row for row in state["legacy_bindings"] if row["task_id"] == child_id).update(video_id="999"),
            lambda state: next(row for row in state["legacy_bindings"] if row["task_id"] == child_id).update(product_id="other"),
            lambda state: find(state, "tasks", child_id).update(status="CANCELLED"),
        ]
        for index, mutation in enumerate(mutations):
            with self.subTest(index=index):
                state = copy.deepcopy(original)
                mutation(state)
                before = self.authorization.read_bytes()
                with self.assertRaises(ExternalBudgetExceeded):
                    inherit_collector_authorization(self.settings.storage_root, state, self.task_id)
                self.assertEqual(self.authorization.read_bytes(), before)

    async def test_manifest_is_required_and_owned_and_zero_paid(self):
        state, expanded = await self.state_without_derived_scope()
        path = Path(expanded["result_path"])
        original_bytes = path.read_bytes()
        original_result = json.loads(original_bytes)
        for key, value in {"status": "FAILED", "task_id": "other", "country": "法国", "keyword": "other", "context_id": "other",
            "paid_requests": 1, "download_submission_count": 1, "hits": [{"video_id": "999", "url": "https://www.tiktok.com/@fixture/video/999"}]}.items():
            with self.subTest(key=key):
                changed = {**original_result, key: value}
                path.write_text(json.dumps(changed))
                with self.assertRaises(ExternalBudgetExceeded):
                    inherit_collector_authorization(self.settings.storage_root, state, self.task_id)
                self.assertEqual(json.loads(self.authorization.read_text())["task_ids"], [self.task_id])
        path.write_bytes(original_bytes)
        other_path = self.root / "copied-discovery.json"
        other_path.write_bytes(original_bytes)
        find(state, "tasks", self.task_id)["context"]["collection_search"]["result_path"] = str(other_path)
        with self.assertRaisesRegex(ExternalBudgetExceeded, "COLLECTOR_AUTHORIZATION_RESULT_INVALID"):
            inherit_collector_authorization(self.settings.storage_root, state, self.task_id)

    async def test_symlink_manifest_is_rejected_without_scope_write(self):
        state, expanded = await self.state_without_derived_scope()
        path = Path(expanded["result_path"])
        target = self.root / "outside-manifest.json"
        target.write_bytes(path.read_bytes())
        path.unlink()
        path.symlink_to(target)
        with self.assertRaisesRegex(ExternalBudgetExceeded, "COLLECTOR_AUTHORIZATION_RESULT_INVALID"):
            inherit_collector_authorization(self.settings.storage_root, state, self.task_id)
        self.assertEqual(json.loads(self.authorization.read_text())["task_ids"], [self.task_id])

    async def test_concurrent_scope_resume_is_idempotent_and_preserves_ledger(self):
        state, expanded = await self.state_without_derived_scope()
        ledger = self.directory / "old-approval.json"
        ledger.write_text(json.dumps({"requests": [{"family": "vision", "request_key": "unrelated:reserved-request", "status": "RESERVED"}]}))
        before = ledger.read_bytes()
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: inherit_collector_authorization(self.settings.storage_root, state, self.task_id), range(8)))
        self.assertEqual(sum(row["changed"] for row in results), 1)
        saved = json.loads(self.authorization.read_text())
        self.assertEqual(set(saved["task_ids"]), set(expanded["task_ids"]))
        self.assertEqual(len(saved["derived_task_scopes"]), 2)
        self.assertEqual(ledger.read_bytes(), before)

    async def test_known_bad_scope_proof_is_not_silently_rebound(self):
        state, expanded = await self.state_without_derived_scope()
        self.approve(derived_task_scopes=[{"task_id": expanded["task_ids"][1], "root_task_id": "different-root"}])
        before = self.authorization.read_bytes()
        with self.assertRaisesRegex(ExternalBudgetExceeded, "COLLECTOR_AUTHORIZATION_SCOPE_CHANGED"):
            inherit_collector_authorization(self.settings.storage_root, state, self.task_id)
        self.assertEqual(self.authorization.read_bytes(), before)

    async def test_scope_failure_keeps_saved_search_and_never_grants_child(self):
        state, expanded = await self.state_without_derived_scope()
        self.repository.mutate(lambda value: find(value, "tasks", expanded["task_ids"][1])["context"]["collection_source"].update(root_task_id="other"))
        result = await self.service.expand_search(self.task_id)
        self.assertTrue(result["reused"])
        self.assertEqual(self.adapter.calls, 1)
        saved = self.repository.state()
        self.assertEqual(find(saved, "runs", expanded["run_id"])["status"], "success")
        self.assertEqual(find(saved, "tasks", self.task_id)["context"]["collection_authorization"]["status"], "BLOCKED")
        with self.assertRaisesRegex(ExternalBudgetExceeded, "EXTERNAL_TASK_NOT_AUTHORIZED"):
            reserve(self.settings.storage_root, "vision", expanded["task_ids"][1] + ":not-sent")
