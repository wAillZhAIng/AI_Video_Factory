"""Workflow polling preserves scopes without decoding unrelated JSON evidence."""
import copy
import json
import threading
import time
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, event

from app.repository import StateRepository
from tests import test_asset_registry_routes as asset_fixture


class WorkflowPollReadTests(unittest.TestCase):
    def setUp(self):
        self.fixture = asset_fixture.AssetRegistryRouteTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.repo = self.fixture.app.state.repository
        self.task_id = "unit-assets-task"
        self.marker = "HISTORICAL_EVIDENCE_MUST_NOT_REACH_WORKFLOW_POLL"

        def add(state):
            task = next(row for row in state["tasks"] if row["id"] == self.task_id)
            other = {**copy.deepcopy(task), "id": "unit-workflow-other"}
            other["context"] = {"retained-evidence": self.marker * 20000}
            task["context"]["retained-evidence"] = self.marker * 20000
            state["tasks"].append(other)
            template = next(row for row in state["runs"] if row["id"] == "unit-person-run")
            for identifier, provider in (
                ("unit-workflow-business", "UnitProvider"),
                ("unit-workflow-additional", "UnitProvider"),
                ("unit-workflow-mock", "mock"),
            ):
                state["runs"].append({**copy.deepcopy(template), "id": identifier, "run_id": identifier,
                    "provider": provider, "resource_info": {"retained-evidence": self.marker * 20000}})
        self.repo.mutate(add)
        for run_id in ("unit-workflow-business", "unit-workflow-additional", "unit-workflow-mock", "unit-workflow-unknown", None):
            self.repo.save_workflow({"id": "workflow-" + str(run_id), "task_id": self.task_id,
                "version": "UNIT_ONLY", "processing_run_id": run_id, "workflow": {"retained": True}, "sha256": "a" * 64})

    def expected(self, task_id, scope):
        snapshots = self.repo.workflows(task_id)
        if scope == "history" or self.repo.app_mode == "mock":
            return snapshots
        run_ids = {row["id"] for row in self.repo.state(scope="production")["runs"] if row["task_id"] == task_id}
        return [row for row in snapshots if (row.get("processing_run_id") in run_ids) == (scope == "production")]

    def test_scopes_match_current_production_run_visibility(self):
        before = self.repo.state()
        for mode in ("integration", "mock"):
            with patch.object(self.repo, "app_mode", mode):
                for task_id in (self.task_id, "tsk-1001", "unit-workflow-other"):
                    for scope in ("production", "history", "technical"):
                        self.assertEqual(self.repo.read_task_workflows(task_id, scope=scope),
                            self.expected(task_id, scope), (mode, task_id, scope))
        self.assertEqual(self.repo.state(), before)

    def test_route_never_loads_state_and_preserves_missing_and_invalid_scope_errors(self):
        expected = {scope: self.expected(self.task_id, scope) for scope in ("production", "history", "technical")}
        with patch.object(self.repo, "state", side_effect=AssertionError("workflow polling must not load the whole state")):
            for scope, rows in expected.items():
                response = self.fixture.client.get(f"/api/tasks/{self.task_id}/workflows?scope={scope}")
                self.assertEqual(response.status_code, 200, response.text[:200])
                self.assertEqual(response.json(), rows)
            self.assertEqual(self.fixture.client.get("/api/tasks/missing/workflows").status_code, 404)
            self.assertEqual(self.fixture.client.get(f"/api/tasks/{self.task_id}/workflows?scope=invalid").status_code, 422)

    def test_large_task_run_and_quality_evidence_never_reaches_json_deserializer(self):
        expected = self.expected(self.task_id, "production")
        decoded = []
        def guarded(raw):
            self.assertNotIn(self.marker, raw)
            decoded.append(len(raw))
            return json.loads(raw)
        projected = StateRepository.__new__(StateRepository)
        projected.__dict__.update(self.repo.__dict__)
        projected.engine = create_engine(self.repo.engine.url, connect_args={"check_same_thread": False}, json_deserializer=guarded)
        self.addCleanup(projected.engine.dispose)
        statements = []
        def capture(_connection, _cursor, statement, _parameters, _context, _executemany):
            statements.append(statement)
        event.listen(projected.engine, "before_cursor_execute", capture)
        with patch.object(projected, "_read", side_effect=AssertionError("whole-state decode forbidden")):
            self.assertEqual(projected.read_task_workflows(self.task_id), expected)
        self.assertTrue(decoded)
        self.assertLess(max(decoded), 10000)
        run_queries = [statement for statement in statements if "FROM processing_runs" in statement]
        self.assertTrue(run_queries)
        self.assertTrue(all("resource_info" not in statement and "logs" not in statement for statement in run_queries))

    def test_empty_workflow_list_reads_only_task_identity_and_snapshots(self):
        statements = []
        def capture(_connection, _cursor, statement, _parameters, _context, _executemany):
            if statement.lstrip().upper().startswith("SELECT"):
                statements.append(statement)
        event.listen(self.repo.engine, "before_cursor_execute", capture)
        try:
            self.assertEqual(self.repo.read_task_workflows("unit-workflow-other"), [])
        finally:
            event.remove(self.repo.engine, "before_cursor_execute", capture)
        self.assertGreaterEqual(len(statements), 2)
        self.assertNotIn("context", statements[0])
        self.assertFalse(any("processing_runs" in statement for statement in statements))

    def test_poll_does_not_wait_on_python_whole_state_lock(self):
        held, release = threading.Event(), threading.Event()
        def hold():
            with self.repo.lock:
                held.set()
                release.wait(5)
        thread = threading.Thread(target=hold)
        thread.start()
        self.assertTrue(held.wait(1))
        try:
            started = time.monotonic()
            self.assertTrue(self.repo.read_task_workflows(self.task_id))
            self.assertTrue(self.repo.read_settings())
            self.assertIsNone(self.repo.read_batch_status("missing"))
            self.assertLess(time.monotonic() - started, 1)
        finally:
            release.set()
            thread.join(1)


if __name__ == "__main__":
    unittest.main()
