"""The former Comfy clock-combination policy is preserved as inert history."""

import copy
import unittest

from app.integrations.production_service import ProductionService


class RetiredCompositionClockCombinationTests(unittest.TestCase):
    def setUp(self):
        self.service = ProductionService.__new__(ProductionService)
        self.task = {
            "id": "task-combination-history",
            "context": {"production": {"composition_time_repair": {
                "status": "FAILED",
                "parent_run_id": "parent-legacy",
                "implementation_identity": {"legacy": "comfy"},
                "clock_combination_key": "immutable-clock-combination",
            }}},
        }
        self.state = {"tasks": [self.task], "runs": []}

    def test_combination_metadata_remains_visible_without_rearming(self):
        before = copy.deepcopy(self.task)

        plan = self.service._composition_time_repair_plan(self.state, self.task, [])

        self.assertEqual(plan["action"], "NONE")
        self.assertFalse(plan["can_auto_repair"])
        self.assertEqual(plan["error_code"], "LEGACY_COMFY_COMPOSITION_RETIRED")
        self.assertEqual(self.task, before)

    def test_old_combination_action_is_retired_regardless_of_policy_fields(self):
        retired = ProductionService._studio_repair_policy({
            "action": "RECOVER_COMPOSITION_CLOCK",
            "can_auto_repair": True,
            "clock_combination_key": "any-old-key",
            "parent_algorithm_version": "any-old-version",
        })

        self.assertEqual(retired["action"], "NONE")
        self.assertFalse(retired["can_auto_repair"])
        self.assertFalse(retired["accepted"])
        self.assertEqual(retired["error_code"], "LEGACY_COMFY_COMPOSITION_RETIRED")


if __name__ == "__main__":
    unittest.main()
