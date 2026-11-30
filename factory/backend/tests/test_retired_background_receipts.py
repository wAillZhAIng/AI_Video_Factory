import json
import sqlite3
import unittest
from unittest.mock import patch

from app.integrations import retired_background_receipts as receipts
from app.integrations.production_service import _resolved_adoption_run
import test_stale_source_family_deletion as fixtures


class RetiredBackgroundReceiptsTests(unittest.TestCase):
    add_asset = fixtures.StaleSourceFamilyDeletionTests.add_asset
    family_plan = fixtures.StaleSourceFamilyDeletionTests.family_plan
    remove_family = fixtures.StaleSourceFamilyDeletionTests.remove_family
    setUp = fixtures.StaleSourceFamilyDeletionTests.setUp
    tearDown = fixtures.StaleSourceFamilyDeletionTests.tearDown

    def ticket(self, execution, status):
        identity = execution * 2
        root = self.settings.storage_root.resolve() / "rpa"
        queue = root / "rpa_queue"
        queue.mkdir(parents=True, exist_ok=True)
        path = root / execution / "background_image_request.json"
        path.parent.mkdir(parents=True)
        request = {"execution_id": execution, "identity": identity, "request_path": str(path)}
        path.write_text(json.dumps(request))
        path.with_name("rpa_response.json").write_text(json.dumps({**request, "status": status}))
        (queue / f"{execution}.json").write_text(json.dumps(request))
        (queue / f"{execution}.claim.json").write_text(json.dumps(request))
        return path, identity

    def test_family_deletion_retires_verified_holds_without_rewriting_runs_or_approving_retries(self):
        asset, media = self.add_asset("unit-old-background")
        remaining, remaining_media = self.add_asset("unit-remaining-background")
        task_id = self.task["id"]
        old_id, export_id = "1" * 32, "2" * 32
        old, identity = self.ticket(old_id, "failed")
        export, export_identity = self.ticket(export_id, "READY")
        run = {"id": "unit-old-rpa", "task_id": task_id, "stage": "background", "status": "waiting_review",
               "error_code": "UNKNOWN_EXTERNAL_REQUEST", "progress": 30, "logs": [],
               "created_at": fixtures.now(), "provider": "BackgroundRPAAdapter"}
        record = {"status": "CONSUMED", "basis": {"request_path": str(old)}, "export_request_path": str(export),
                  "binding": {"identity": identity, "export_identity": export_identity}}
        self.repository.mutate(lambda state: (state["runs"].append(run),
            next(task for task in state["tasks"] if task["id"] == task_id)["context"].update(
                production={"existing_background_adoption": record})))
        proof = {"original_run_id": run["id"], "original_execution_id": old_id, "export_execution_id": export_id}
        with patch.object(receipts, "reconciled_existing_background", return_value=None):
            plan = self.family_plan([asset["id"]])
            self.assertFalse(plan["can_delete"])
            self.assertIn("RPA_RECEIPT_PROOF_UNVERIFIED", plan["reasons"])
        with patch.object(receipts, "reconciled_existing_background", return_value=proof):
            plan = self.family_plan([asset["id"]])
            self.assertTrue(plan["can_delete"], plan)
            self.assertEqual(len(plan["retired_background_receipts"]), 1)
            result = self.remove_family(plan)
            self.assertEqual(result.status_code, 200, result.text)
        self.assertFalse(media.exists())
        state = self.repository.state()
        original = next(row for row in state["runs"] if row["id"] == run["id"])
        self.assertEqual(original["error_code"], "UNKNOWN_EXTERNAL_REQUEST")
        self.assertTrue(_resolved_adoption_run(state, original, self.settings.storage_root))
        self.assertFalse(_resolved_adoption_run(state, {**original, "status": "running"}, self.settings.storage_root))
        self.assertTrue(remaining_media.exists())
        follow_up = self.family_plan([remaining["id"]])
        self.assertTrue(follow_up["can_delete"], follow_up)
        self.assertEqual(follow_up["retired_background_receipts"], plan["retired_background_receipts"])
        self.assertEqual(self.remove_family(follow_up).status_code, 200)
        self.assertFalse(remaining_media.exists())
        state = self.repository.state()
        self.assertTrue(_resolved_adoption_run(state, original, self.settings.storage_root))
        with sqlite3.connect(self.settings.database_url.removeprefix("sqlite:///")) as db:
            self.assertEqual(set(receipts.retired_background_ticket_requests(db, self.settings.storage_root)), {old_id, export_id})
            export.with_name("rpa_response.json").write_text("{}")
            self.assertEqual(receipts.retired_background_ticket_requests(db, self.settings.storage_root), {})
        self.assertFalse(_resolved_adoption_run(state, original, self.settings.storage_root))
