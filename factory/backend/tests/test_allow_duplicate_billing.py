import asyncio
import copy
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest

from app.config import Settings, load_runtime_settings
from app.integrations.production_service import ProductionService
import test_runtime_adoption_canonical as fixtures


class SnapshotRepository:
    def __init__(self, state):
        self.saved = copy.deepcopy(state)

    def state(self):
        return copy.deepcopy(self.saved)

    def mutate(self, change):
        candidate = self.state()
        change(candidate)
        self.saved = candidate


class AllowDuplicateBillingTests(unittest.IsolatedAsyncioTestCase):
    def test_settings_default_and_runtime_default(self):
        self.assertFalse(Settings().allow_duplicate_billing)
        self.assertTrue(load_runtime_settings().allow_duplicate_billing)
        self.assertFalse(load_runtime_settings(allow_duplicate_billing=False).allow_duplicate_billing)

    def test_normalize_external_result_keeps_retryable_when_allowed(self):
        res = ProductionService._normalize_external_result(
            "prompt",
            {"status": "FAILED", "error_code": "UNKNOWN_EXTERNAL_REQUEST", "error_message": "timeout"},
            allow_duplicate_billing=True,
        )
        self.assertEqual(res["status"], "FAILED")
        self.assertTrue(res["retryable"])
        self.assertEqual(res["error_code"], "UNKNOWN_EXTERNAL_REQUEST")

    async def test_cancel_serial_queue_and_assert_manual_allow_unknown_external(self):
        fixture = fixtures.CanonicalRuntimeAdoptionTests("runTest")
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        state = fixture.state
        state["batches"][0].update(status="COMPLETED_WITH_ERRORS", active_task_id=None)
        group = fixture.task["context"]["person_serial_queues"][0]
        group.update(status="ACTIVE", cursor=0, items=group["items"][:1], completed=[])
        fixture.task["context"]["production"]["waiting"] = {
            "status": "WAITING_MANUAL",
            "reason": "UNKNOWN_EXTERNAL_REQUEST",
            "stage": "prompt",
        }
        service = ProductionService.__new__(ProductionService)
        service.settings = SimpleNamespace(storage_root=fixture.root, allow_duplicate_billing=True)
        service.repository = SnapshotRepository(state)
        service.start_lock = asyncio.Lock()
        service.person_serial_lock = asyncio.Lock()
        service.ai_person_handoff_lock = asyncio.Lock()

        service._assert_manual_person_no_unknown_external(state, fixture.task["id"], state["assets"][0])
        cancelled = await service.cancel_person_serial_queue(group["id"])
        self.assertEqual(cancelled["status"], "CANCELLED")

    def test_archive_request_state_allows_unlimited_retries(self):
        bg_root = Path(__file__).resolve().parents[3] / "background_engine"
        if str(bg_root) not in sys.path:
            sys.path.insert(0, str(bg_root))
        from prompts import _archive_request_state

        with tempfile.TemporaryDirectory() as tmp:
            req = Path(tmp) / "prompt_request.json"
            for attempt in range(1, 5):
                state = {"identity": {"id": 1}, "attempt": attempt, "status": "response_unknown"}
                next_attempt, archived = _archive_request_state(req, state)
                self.assertEqual(next_attempt, attempt + 1)
                self.assertEqual(archived.name, f"prompt_request.attempt-{attempt:03d}.json")
                self.assertEqual(json.loads(archived.read_text())["attempt"], attempt)
