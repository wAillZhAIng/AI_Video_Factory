"""Changing the active policy must unblock every queue entry without losing request history."""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from app.integrations.external_budget import ExternalBudgetExceeded, authorization_status, reserve
from app.integrations.production_service import ProductionService
from app.integrations.videofusion_production_permit import PRODUCTION_SCOPE
from scripts.enable_unlimited_background import enable_unlimited_background


class StandingBackgroundProductionTests(unittest.TestCase):
    def test_existing_and_later_tasks_are_unlimited_in_scheduler_and_worker(self):
        with TemporaryDirectory() as tmp:
            storage = Path(tmp)
            directory = storage / "external_budget"
            directory.mkdir()
            active = directory / "active.json"
            active.write_text(json.dumps({"id": "original", "status": "APPROVED", "scope": PRODUCTION_SCOPE,
                "limits": {"prompt": 1, "background": 1}, "task_ids": [],
                "task_ids_by_family": {"prompt": ["first"], "background": ["first"]},
                "videofusion_bound_permits": {"handoff": {"task_id": "first"}}}))
            old_ledger = directory / "original.json"
            old_ledger.write_text(json.dumps({"authorization_id": "original", "requests": [
                {"family": "background", "request_key": "first:BG01", "status": "RESERVED"}]}))
            receiver = SimpleNamespace(settings=SimpleNamespace(storage_root=storage))
            scheduler = lambda task, family: ProductionService._external_authorization(receiver, task, family)
            self.assertEqual(scheduler("next", "background")["error_code"], "EXTERNAL_TASK_NOT_AUTHORIZED")
            before = old_ledger.read_bytes()
            self.assertEqual(enable_unlimited_background(storage), "original")
            self.assertEqual(old_ledger.read_bytes(), before)
            self.assertEqual(json.loads(active.read_text())["videofusion_bound_permits"], {"handoff": {"task_id": "first"}})
            ready_bytes = active.read_bytes()
            enable_unlimited_background(storage)
            self.assertEqual(active.read_bytes(), ready_bytes)
            for task in ("next", "later"):
                for family in ("prompt", "background"):
                    self.assertTrue(scheduler(task, family)["ready"])
                    self.assertIsNone(authorization_status(storage, family, task)["limit"])
                    reserve(storage, family, f"{task}:new")
            with self.assertRaisesRegex(ExternalBudgetExceeded, "UNKNOWN_EXTERNAL_REQUEST"):
                reserve(storage, "background", "first:BG01")
            self.assertFalse(authorization_status(storage, "vision", "next", collector=True)["ready"])

    def test_unrelated_existing_policy_is_unchanged(self):
        with TemporaryDirectory() as tmp:
            storage = Path(tmp)
            directory = storage / "external_budget"
            directory.mkdir()
            active = directory / "active.json"
            active.write_text('{"id":"collector","scope":"COLLECTOR_PRODUCT_AND_SEMANTIC_ANALYSIS_ONLY","status":"APPROVED","limits":{"vision":8}}')
            before = active.read_bytes()
            with self.assertRaises(ValueError):
                enable_unlimited_background(storage)
            self.assertEqual(active.read_bytes(), before)
