"""Discovery lineage must not extend authorization for retired history."""
import copy
import unittest

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app import models
from app.integrations.external_budget import inherit_collector_authorization
from tests import test_collector_budget_lineage as fixtures


class CollectorRetirementTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.CollectorBudgetLineageTests.asyncSetUp
    asyncTearDown = fixtures.CollectorBudgetLineageTests.asyncTearDown
    approve = fixtures.CollectorBudgetLineageTests.approve
    state_without_derived_scope = fixtures.CollectorBudgetLineageTests.state_without_derived_scope

    def retire(self, task_id, *, batch=False):
        with Session(self.repository.engine) as session:
            if batch:
                session.add(models.ProductionBatch(id="retired-batch", status="COMPLETED", task_ids=[task_id],
                    items=[], summary={"history_retirement": None}, created_at=models.utc_now(), updated_at=models.utc_now()))
            else:
                task = session.get(models.Task, task_id)
                task.context = {**task.context, "history_retirement": None}
            session.commit()

    def evidence(self):
        return {str(path.relative_to(self.settings.storage_root)): path.read_bytes()
                for path in self.settings.storage_root.rglob("*") if path.is_file()}

    async def test_low_level_inheritance_rejects_retired_root_or_child_before_any_file_write(self):
        state, expanded = await self.state_without_derived_scope()
        for target in (self.task_id, expanded["task_ids"][1]):
            for batch in (False, True):
                for dry_run in (False, True):
                    with self.subTest(target=target, batch=batch, dry_run=dry_run):
                        self.approve()
                        value = copy.deepcopy(state)
                        if batch:
                            value["batches"].append({"id": "retired", "task_ids": [target],
                                "summary": {"history_retirement": None}})
                        else:
                            next(row for row in value["tasks"] if row["id"] == target)["context"]["history_retirement"] = None
                        before = self.evidence()
                        with self.assertRaisesRegex(ValueError, "HISTORY_RETIRED"):
                            inherit_collector_authorization(self.settings.storage_root, value, self.task_id, dry_run=dry_run)
                        self.assertTrue(self.evidence() == before, "authorization and evidence files unchanged")
        self.approve()
        self.assertTrue(inherit_collector_authorization(self.settings.storage_root, state, self.task_id)["changed"])

    async def test_child_queue_rejects_retired_discovery_root_without_authorization_changes(self):
        _, expanded = await self.state_without_derived_scope()
        child_id = expanded["task_ids"][1]
        self.adapter.dry_run = lambda _context: {"ok": True, "checks": []}
        self.retire(self.task_id)
        before, files = self.repository.state(), self.evidence()
        with self.assertRaises(HTTPException) as caught:
            await self.service.queue(child_id)
        self.assertEqual(caught.exception.status_code, 409)
        self.assertIn("HISTORY_RETIRED", str(caught.exception.detail))
        self.assertEqual(self.repository.state(), before)
        self.assertTrue(self.evidence() == files, "authorization and evidence files unchanged")

    async def test_ready_search_rejects_retired_child_batch_without_authorization_changes(self):
        _, expanded = await self.state_without_derived_scope()
        self.retire(expanded["task_ids"][1], batch=True)
        before, files = self.repository.state(), self.evidence()
        with self.assertRaises(HTTPException) as caught:
            await self.service.expand_search(self.task_id)
        self.assertEqual(caught.exception.status_code, 409)
        self.assertIn("HISTORY_RETIRED", str(caught.exception.detail))
        self.assertEqual(self.repository.state(), before)
        self.assertTrue(self.evidence() == files, "authorization and evidence files unchanged")


if __name__ == "__main__":
    unittest.main()
