"""Boundary tests for retired Comfy composition-clock repair records.

The original test module exercised the Comfy worker, generated temporary
graphs, and asserted that a button could re-dispatch the worker. That worker
is deliberately retired: historical evidence remains readable, but it must
not become a runnable repair action again.
"""

import copy
import unittest
from unittest.mock import AsyncMock

from app.integrations.production_service import ProductionService


class StateRepository:
    """Small in-memory repository; no renderer, provider, or file access."""

    def __init__(self, state):
        self.value = state

    def state(self):
        return self.value

    def mutate(self, callback):
        return callback(self.value)


class RetiredCompositionClockTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.task = {
            "id": "task-retired-clock",
            "status": "RUNNING",
            "current_stage": "compose",
            "context": {
                "production": {
                    "composition_time_repair": {
                        "status": "AUTHORIZED",
                        "parent_run_id": "legacy-parent",
                        "child_run_id": "legacy-child",
                        "clock_combination_key": "historic-clock-key",
                    }
                }
            },
        }
        self.batch = {
            "id": "batch-retired-clock",
            "status": "RUNNING",
            "active_task_id": self.task["id"],
            "items": [{"task_id": self.task["id"], "status": "RUNNING", "stage": "compose"}],
        }
        self.state = {
            "tasks": [self.task],
            "batches": [self.batch],
            "runs": [],
            "assets": [],
            "audits": [],
        }
        self.service = ProductionService.__new__(ProductionService)
        self.service.repository = StateRepository(self.state)
        self.service._task_checkpoint = AsyncMock()

    async def test_historical_clock_record_is_readable_but_never_repairable(self):
        before = copy.deepcopy(self.state)

        plan = self.service._composition_time_repair_plan(self.state, self.task, [])

        self.assertEqual(plan["repair_domain"], "retired_composition")
        self.assertEqual(plan["action"], "NONE")
        self.assertFalse(plan["can_auto_repair"])
        self.assertEqual(plan["error_code"], "LEGACY_COMFY_COMPOSITION_RETIRED")
        self.assertEqual(plan["run_id"], "legacy-child")
        self.assertEqual(self.state, before)

    async def test_legacy_compose_run_is_exposed_as_history_not_a_dispatch_plan(self):
        self.task["context"]["production"].pop("composition_time_repair")
        run = {
            "id": "legacy-compose-run",
            "task_id": self.task["id"],
            "stage": "compose",
            "provider": "FactoryCompositionTimeRepair",
            "status": "failed",
        }

        plan = self.service._composition_time_repair_plan(self.state, self.task, [run])

        self.assertEqual(plan["run_id"], run["id"])
        self.assertEqual(plan["action"], "NONE")
        self.assertFalse(plan["can_auto_repair"])

    async def test_direct_legacy_clock_action_is_governed_before_any_dispatch(self):
        result = await self.service._apply_repair_plan(
            self.task["id"],
            {"action": "RECOVER_COMPOSITION_CLOCK", "can_auto_repair": True},
        )

        self.assertEqual(result["repair_domain"], "retired_composition")
        self.assertEqual(result["action"], "NONE")
        self.assertFalse(result["accepted"])
        self.assertEqual(result["error_code"], "LEGACY_COMFY_COMPOSITION_RETIRED")

    async def test_scheduler_retires_authorized_intent_before_any_legacy_worker(self):
        await self.service._task(self.batch["id"], self.task["id"])

        self.service._task_checkpoint.assert_awaited_once_with(self.batch["id"], self.task["id"])
        intent = self.task["context"]["production"]["composition_time_repair"]
        self.assertEqual(intent["status"], "RETIRED")
        self.assertEqual(intent["error_code"], "LEGACY_COMFY_COMPOSITION_RETIRED")
        self.assertEqual(self.task["status"], "FAILED")
        self.assertEqual(self.batch["status"], "PAUSED")
        self.assertEqual(self.batch["items"][0]["status"], "PAUSED")
        self.assertFalse(hasattr(self.service, "_run_composition_time_repair"))


if __name__ == "__main__":
    unittest.main()
