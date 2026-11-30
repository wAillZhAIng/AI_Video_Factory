import json
import unittest
from copy import deepcopy
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app import models as m
from app.domain import now
from app.integrations.asset_registry import AssetRegistry, file_hash
from app.integrations.production_service import ProductionService
import test_stale_source_family_deletion as fixtures


class FamilyQueueScopeTests(unittest.TestCase):
    add_asset = fixtures.StaleSourceFamilyDeletionTests.add_asset
    family_plan = fixtures.StaleSourceFamilyDeletionTests.family_plan
    remove_family = fixtures.StaleSourceFamilyDeletionTests.remove_family
    tearDown = fixtures.StaleSourceFamilyDeletionTests.tearDown

    def setUp(self):
        fixtures.StaleSourceFamilyDeletionTests.setUp(self)
        self.registry = AssetRegistry(self.repository, self.settings)
        self.first = deepcopy(self.task)
        self.second = {**deepcopy(self.task), "id": "unit-queue-independent-b", "status": "COMPLETED",
            "context": {"production": {"automatic": True, "review_approved": True, "sentinel": "KEEP_B"}}}
        self.repository.mutate(lambda state: state["tasks"].append(self.second))
        self.assets_a = self.make_family(self.first, "a", 1)
        self.assets_b = self.make_family(self.second, "b", 20)
        self.task = self.first
        self.group = {"id": "arbitrary-scheduling-id-not-a-prefix", "request_id": "original-request",
            "status": "COMPLETED", "cursor": 2,
            "items": [self.member(self.first, self.assets_a), self.member(self.second, self.assets_b)],
            "completed": [{"task_id": self.first["id"], "person_asset_id": self.assets_a[1]["id"]},
                          {"task_id": self.second["id"], "person_asset_id": self.assets_b[1]["id"]}]}
        self.repository.mutate(lambda state: next(task for task in state["tasks"] if task["id"] == self.first["id"])
            .update(context={"person_serial_queues": [deepcopy(self.group)]}))
        self.service = ProductionService.__new__(ProductionService)
        self.service.repository, self.service.settings = self.repository, self.settings

    def make_family(self, task, label, number):
        self.task = task
        source, _ = self.add_asset("unit-queue-source-" + label, "source")
        person, _ = self.add_asset("unit-queue-person-" + label, "person",
            reference={"source_asset_id": source["id"], "alpha_sha256": label * 64, "version": 1})
        result = [source, person]
        additions = []
        for ordinal in range(number):
            background_path = self.settings.storage_root / f"background-{label}-{ordinal}.png"
            composition_path = self.settings.storage_root / f"composition-{label}-{ordinal}.mp4"
            for path in (background_path, composition_path):
                path.write_bytes(path.name.encode())
            background = {**deepcopy(self.template), "id": f"unit-queue-bg-{label}-{ordinal}", "task_id": task["id"],
                "type": "background", "status": "READY", "registry_status": "registered", "storage_path": str(background_path),
                "external_path": str(background_path), "sha256": file_hash(background_path), "size": background_path.stat().st_size,
                "legacy_reference": {"person_asset_id": person["id"]}, "created_at": now()}
            composition = {**deepcopy(background), "id": f"unit-queue-compose-{label}-{ordinal}", "type": "compose",
                "storage_path": str(composition_path), "external_path": str(composition_path), "sha256": file_hash(composition_path),
                "size": composition_path.stat().st_size,
                "legacy_reference": {"person_asset_id": person["id"], "background_asset_id": background["id"]}}
            additions.extend([background, composition])
        self.repository.mutate(lambda state: (state["assets"].extend(additions),
            next(row for row in state["tasks"] if row["id"] == task["id"])["context"].setdefault("production", {})
                .update(current_person_asset_id=person["id"])))
        return result + additions

    @staticmethod
    def member(task, assets):
        return {"task_id": task["id"], "source_asset_id": assets[0]["id"], "source_sha256": assets[0]["sha256"],
            "person_asset_id": assets[1]["id"], "rgb_sha256": assets[1]["sha256"],
            "alpha_sha256": assets[1]["legacy_reference"]["alpha_sha256"]}

    def update_group(self, **updates):
        self.repository.mutate(lambda state: next(task for task in state["tasks"] if task["id"] == self.first["id"])
            ["context"]["person_serial_queues"][0].update(updates))

    def test_completed_queue_does_not_delete_independent_twenty_outputs_or_cancel_task(self):
        before_b = self.repository.read_task(self.second["id"])
        self.repository.mutate(lambda state: state["reviews"].append({"id": "unit-review-b", "task_id": self.second["id"],
            "asset_id": self.assets_b[-1]["id"], "status": "approved", "issues": [], "note": "KEEP_B"}))
        plan = self.family_plan([self.assets_a[0]["id"]])
        self.assertEqual(set(plan["expanded_asset_ids"]), {row["id"] for row in self.assets_a})
        self.assertEqual(plan["affected_task_ids"], [self.first["id"]])
        queue_record = next(row for row in plan["records"] if row["id"].endswith(self.group["id"]))
        self.assertEqual(queue_record["action"], "DETACH")
        self.assertFalse(any(edge["reason"] == "EXPLICIT_VERSION_RECORD" and
            ({edge["from_asset_id"], edge["to_asset_id"]} & {row["id"] for row in self.assets_b})
            for edge in plan["edges"]))
        response = self.remove_family(plan)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.repository.read_task(self.second["id"]), before_b)
        for row in self.assets_b:
            self.assertIsNotNone(self.repository.read_asset(row["id"]))
            self.assertTrue(self.registry.read_path(row["storage_path"]).exists())
        self.assertIsNotNone(next(row for row in self.repository.read_reviews(self.second["id"]) if row["id"] == "unit-review-b"))
        state = self.repository.state()
        queue = next(task for task in state["tasks"] if task["id"] == self.first["id"])["context"]["person_serial_queues"][0]
        self.assertEqual(queue["status"], "COMPLETED")
        self.assertEqual(queue["request_id"], "original-request")
        self.assertEqual(queue["request_task_ids"], [self.first["id"], self.second["id"]])
        self.assertEqual(queue["cursor"], 1)
        self.assertEqual(queue["items"], [self.group["items"][1]])
        self.assertEqual(queue["completed"], [self.group["completed"][1]])
        status = self.service._person_serial_status_from_state(state, queue_id=queue["id"])
        self.assertEqual(status["status"], "COMPLETED")
        self.assertIsNone(status["active_task_id"])
        self.assertEqual(status["items"][0]["task_id"], self.second["id"])
        self.assertEqual(self.service._serial_request_match(state, "original-request", queue["request_task_ids"]), queue)
        with self.assertRaises(HTTPException):
            self.service._serial_request_match(state, "original-request", [self.second["id"]])
        with Session(self.repository.engine) as session:
            audit = json.loads(session.get(m.AuditLog, response.json()["audit_id"]).message)
            self.assertEqual(audit["record_snapshots"]["task_context:" + queue_record["id"]], self.group)
        # Read-only guard accepts the surviving identity without launching it.
        guard_state = deepcopy(state)
        guard_queue = next(task for task in guard_state["tasks"] if task["id"] == self.first["id"])["context"]["person_serial_queues"][0]
        guard_queue.update(status="ACTIVE", cursor=0)
        self.service._serial_guard(guard_state, [self.second["id"]], verify_media=False)

    def test_queue_copy_on_unselected_task_is_detached_without_status_or_production_change(self):
        copy = {**deepcopy(self.group), "id": "independent-owner-receipt"}
        self.repository.mutate(lambda state: next(task for task in state["tasks"] if task["id"] == self.second["id"])
            ["context"].update(person_serial_queues=[copy]))
        before = self.repository.read_task(self.second["id"])
        plan = self.family_plan([self.assets_a[0]["id"]])
        self.assertEqual(plan["affected_task_ids"], [self.first["id"]])
        result = self.remove_family(plan)
        self.assertEqual(result.status_code, 200, result.text)
        after = self.repository.read_task(self.second["id"])
        self.assertEqual(after["status"], before["status"])
        self.assertEqual(after["updated_at"], before["updated_at"])
        self.assertEqual(after["context"]["production"], before["context"]["production"])
        queue = after["context"]["person_serial_queues"][0]
        self.assertEqual(queue["items"], [self.group["items"][1]])
        self.assertEqual(queue["cursor"], 1)
        self.assertEqual(queue["status"], "COMPLETED")

    def test_active_and_paused_queue_edits_are_explicitly_blocked_before_deletion(self):
        for status in ("ACTIVE", "PAUSED", "RUNNING", "QUEUED"):
            with self.subTest(status=status):
                self.update_group(status=status, cursor=1)
                plan = self.family_plan([self.assets_a[0]["id"]])
                self.assertEqual(set(plan["expanded_asset_ids"]), {row["id"] for row in self.assets_a})
                self.assertIn("OPERATIONAL_QUEUE_IN_USE", plan["reasons"])
                response = self.remove_family(plan)
                self.assertEqual(response.status_code, 409)
                for row in self.assets_a + self.assets_b:
                    self.assertIsNotNone(self.repository.read_asset(row["id"]))

    def test_malformed_queue_cursor_cannot_fall_back_to_version_record_linkage(self):
        for cursor in (True, "2", -1, 3):
            with self.subTest(cursor=cursor):
                self.update_group(cursor=cursor)
                plan = self.family_plan([self.assets_a[0]["id"]])
                self.assertEqual(set(plan["expanded_asset_ids"]), {row["id"] for row in self.assets_a})
                self.assertIn("OPERATIONAL_QUEUE_METADATA_UNVERIFIED", plan["reasons"])
                self.assertEqual(self.remove_family(plan).status_code, 409)

    def test_malformed_items_and_unrecognized_status_are_protected(self):
        for update in ({"items": {"a": self.group["items"][0], "b": self.group["items"][1]}},
                       {"items": self.group["items"], "status": "UNKNOWN_QUEUE_STATE"}):
            with self.subTest(update=update):
                self.update_group(**update)
                plan = self.family_plan([self.assets_a[0]["id"]])
                self.assertEqual(set(plan["expanded_asset_ids"]), {row["id"] for row in self.assets_a})
                self.assertIn("OPERATIONAL_QUEUE_METADATA_UNVERIFIED", plan["reasons"])
                self.assertEqual(self.remove_family(plan).status_code, 409)

    def test_empty_queue_retains_receipt_but_is_not_active_or_completed(self):
        plan = self.family_plan([self.assets_a[0]["id"], self.assets_b[0]["id"]])
        result = self.remove_family(plan)
        self.assertEqual(result.status_code, 200, result.text)
        state = self.repository.state()
        queue = next(task for task in state["tasks"] if task["id"] == self.first["id"])["context"]["person_serial_queues"][0]
        self.assertEqual(queue["status"], "CANCELLED")
        self.assertEqual(queue["cursor"], 0)
        self.assertEqual(queue["items"], [])
        self.assertEqual(queue["completed"], [])
        self.assertEqual(queue["request_task_ids"], [self.first["id"], self.second["id"]])
        self.assertEqual(queue["asset_family_deletions"][0]["previous_status"], "COMPLETED")
        status = self.service._person_serial_status_from_state(state, queue_id=queue["id"])
        self.assertEqual(status["status"], "CANCELLED")
        self.assertIsNone(status["active_task_id"])

    def test_multitask_batch_preserves_unselected_item_and_pause_state(self):
        self.repository.mutate(lambda state: (state["batches"].append({"id": "unit-shared-batch", "task_ids": [self.first["id"], self.second["id"]],
            "items": [{"task_id": self.first["id"], "status": "QUEUED", "source_asset_id": self.assets_a[0]["id"]},
                      {"task_id": self.second["id"], "status": "WAITING_REVIEW", "person_asset_id": self.assets_b[1]["id"]}],
            "status": "PAUSED", "summary": {}, "created_at": now(), "updated_at": now()}),
            next(task for task in state["tasks"] if task["id"] == self.first["id"])["context"].update(
                historical_batch={"id": "unit-context-batch", "status": "COMPLETED", "task_ids": [self.first["id"], self.second["id"]],
                    "items": [deepcopy(self.group["items"][0]), deepcopy(self.group["items"][1])]})))
        before = next(batch for batch in self.repository.state()["batches"] if batch["id"] == "unit-shared-batch")
        plan = self.family_plan([self.assets_a[0]["id"]])
        self.assertEqual(plan["affected_task_ids"], [self.first["id"]])
        result = self.remove_family(plan)
        self.assertEqual(result.status_code, 200, result.text)
        after = next(batch for batch in self.repository.state()["batches"] if batch["id"] == "unit-shared-batch")
        self.assertEqual(after["status"], "PAUSED")
        self.assertEqual(after["items"][1], before["items"][1])
        self.assertEqual(after["items"][0]["status"], "CANCELLED")

    def test_real_version_nested_links_remain_but_stale_queue_member_is_not_provenance(self):
        self.task = self.first
        unrelated, _ = self.add_asset("unit-unrelated-same-task-source", "source")
        version, _ = self.add_asset("unit-real-person-version", "person")
        self.repository.mutate(lambda state: next(task for task in state["tasks"] if task["id"] == self.first["id"])["context"].update(
            versions=[{"id": "actual-version", "person_asset_id": self.assets_a[1]["id"], "nested": {"output_asset_id": version["id"]}}]))
        self.repository.mutate(lambda state: next(task for task in state["tasks"] if task["id"] == self.first["id"])
            ["context"]["person_serial_queues"][0]["items"][0].update(source_asset_id=unrelated["id"]))
        plan = self.family_plan([self.assets_a[0]["id"]])
        self.assertEqual(set(plan["expanded_asset_ids"]), {version["id"], *(row["id"] for row in self.assets_a)})
        self.assertNotIn(unrelated["id"], plan["expanded_asset_ids"])
        self.assertFalse(set(row["id"] for row in self.assets_b) & set(plan["expanded_asset_ids"]))

    def test_real_shared_physical_file_still_links_tasks_independently_of_queue(self):
        self.repository.mutate(lambda state: next(asset for asset in state["assets"] if asset["id"] == self.assets_b[0]["id"])
            .update(storage_path=self.assets_a[0]["storage_path"], external_path=self.assets_a[0]["storage_path"],
                    sha256=self.assets_a[0]["sha256"], size=self.assets_a[0]["size"]))
        plan = self.family_plan([self.assets_a[0]["id"]])
        self.assertEqual(set(plan["expanded_asset_ids"]), {row["id"] for row in self.assets_a + self.assets_b})
        self.assertEqual(set(plan["affected_task_ids"]), {self.first["id"], self.second["id"]})
        self.assertTrue(any(edge["reason"] == "SHARED_PHYSICAL_FILE" for edge in plan["edges"]))

    def test_running_task_referenced_only_by_completed_queue_remains_unaffected(self):
        self.repository.mutate(lambda state: (next(task for task in state["tasks"] if task["id"] == self.second["id"])
            ["context"].update(person_serial_queues=[{**deepcopy(self.group), "id": "other-completed-receipt"}]),
            state["runs"].append({"id": "unit-b-running", "task_id": self.second["id"], "stage": "cutout", "status": "running",
                "progress": 10, "logs": [], "created_at": now(), "provider": "UNIT_TEST_ONLY"})))
        plan = self.family_plan([self.assets_a[0]["id"]])
        self.assertTrue(plan["can_delete"], plan["reasons"])
        self.assertEqual(plan["affected_task_ids"], [self.first["id"]])
        response = self.remove_family(plan)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.repository.read_run("unit-b-running")["status"], "running")
        self.assertEqual(self.repository.read_task(self.second["id"])["status"], "COMPLETED")


if __name__ == "__main__":
    unittest.main()
