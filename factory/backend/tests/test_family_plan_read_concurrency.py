import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app import models as m
from app.integrations.asset_registry import AssetRegistry, file_hash
import test_stale_source_family_deletion as fixtures


class FamilyPlanReadConcurrencyTests(unittest.TestCase):
    tearDown = fixtures.StaleSourceFamilyDeletionTests.tearDown
    add_asset = fixtures.StaleSourceFamilyDeletionTests.add_asset
    family_plan = fixtures.StaleSourceFamilyDeletionTests.family_plan
    remove_family = fixtures.StaleSourceFamilyDeletionTests.remove_family
    same_path_sources = fixtures.StaleSourceFamilyDeletionTests.same_path_sources

    def setUp(self):
        fixtures.StaleSourceFamilyDeletionTests.setUp(self)
        self.registry = AssetRegistry(self.repository, self.settings)

    def test_plan_does_not_wait_for_unrelated_python_write_or_preview_lock(self):
        first, second, path = self.same_path_sources()
        before = self.repository.state()
        content_hash = file_hash(path)
        acquired, release = threading.Event(), threading.Event()

        def hold_locks():
            with self.registry.alpha_preview_lock, self.repository.lock:
                acquired.set()
                release.wait(5)

        holder = threading.Thread(target=hold_locks)
        holder.start()
        self.assertTrue(acquired.wait(1))
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            future = pool.submit(self.registry.family_deletion_plan, [first["id"]], scope="production")
            plan = future.result(timeout=1)
            self.assertTrue(plan["can_delete"], plan)
            self.assertEqual(set(plan["expanded_asset_ids"]), {first["id"], second["id"]})
        finally:
            release.set()
            holder.join(2)
            pool.shutdown(wait=True)
        self.assertEqual(self.repository.state(), before, "read-only plan must not change records")
        self.assertEqual(file_hash(path), content_hash, "read-only plan must not change files")

    def test_plan_has_consistent_snapshot_and_delete_rechecks_new_reference(self):
        first, second, path = self.same_path_sources()
        with self.repository.engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA journal_mode=WAL")
        original = self.repository._read
        failures = []

        def commit_review():
            try:
                with Session(self.repository.engine) as session:
                    session.add(m.Review(id="unit-new-concurrent-review", task_id=first["task_id"],
                        asset_id=first["id"], status="pending", issues=[], note="new reference"))
                    session.commit()
            except BaseException as exc:
                failures.append(exc)

        def read_then_commit(session):
            state = original(session)
            writer = threading.Thread(target=commit_review)
            writer.start()
            writer.join(2)
            self.assertFalse(writer.is_alive(), "WAL writer should commit during plan snapshot")
            self.assertEqual(failures, [])
            return state

        with patch.object(self.repository, "_read", side_effect=read_then_commit):
            plan = self.registry.family_deletion_plan([first["id"]], scope="production")
        self.assertNotIn("unit-new-concurrent-review", {row["id"] for row in plan["records"]})
        with self.assertRaises(HTTPException) as raised:
            self.registry.delete_family([first["id"]], plan["fingerprint"], scope="production",
                confirmed=True, impact_confirmed=True)
        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(raised.exception.detail["code"], "DELETE_PLAN_CHANGED")
        self.assertIsNotNone(self.repository.read_asset(first["id"]))
        self.assertIsNotNone(self.repository.read_asset(second["id"]))
        self.assertTrue(path.exists())


if __name__ == "__main__":
    unittest.main()
