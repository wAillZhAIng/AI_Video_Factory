import json
import time
import unittest
from collections import Counter
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.domain import now
from app.integrations.asset_registry import AssetRegistry
import test_stale_source_family_deletion as fixtures


class CountedHistory(dict):
    value_visits = 0

    def values(self):
        type(self).value_visits += 1
        return super().values()

    def items(self):
        type(self).value_visits += 1
        return super().items()


class AssetFamilyPlanIndexTests(unittest.TestCase):
    add_asset = fixtures.StaleSourceFamilyDeletionTests.add_asset
    family_plan = fixtures.StaleSourceFamilyDeletionTests.family_plan
    remove_family = fixtures.StaleSourceFamilyDeletionTests.remove_family
    tearDown = fixtures.StaleSourceFamilyDeletionTests.tearDown

    def setUp(self):
        fixtures.StaleSourceFamilyDeletionTests.setUp(self)
        self.registry = AssetRegistry(self.repository, self.settings)

    def test_context_index_matches_full_leaf_equality_and_legacy_record_order(self):
        first = {"id": "task-a", "context": {"id": "outer", "note": "ast-note",
            "not-a-value": {"ast-key-only": 1}, "path": ["/tmp/exact", "/tmp/exact-extra"],
            "children": [{"id": "inner", "source_asset_id": "ast-source", "nested": {"person_asset_id": "ast-person"}},
                {"id": "text-only", "text": "ast-note"}], "numbers": [False, None, 12]}}
        second = {"id": "task-b", "context": {"deep": [{"path": "/tmp/exact"}], "note": "ast-source-extra"}}
        tasks = [first, second]
        tokens = {"ast-note", "ast-source", "ast-person", "ast-key-only", "/tmp/exact", "absent"}
        index = self.registry._family_context_index(tasks, tokens)
        for token in tokens:
            expected = [task["id"] for task in tasks if self.registry._contains_identifier(task["context"], token)]
            self.assertEqual(index["references"].get(token, []), expected, token)
        for task in tasks:
            self.assertEqual(index["families_by_task"][task["id"]], self.registry._family_ids(task["context"]))
            legacy = list(self.registry._context_records(task["context"]))
            indexed = index["records_by_task"][task["id"]]
            self.assertEqual([id(record) for record, _ in indexed], [id(record) for record in legacy])
            for record, identifiers in indexed:
                self.assertEqual(identifiers, self.registry._family_ids(record))
        self.assertEqual(index["families_by_task"][first["id"]], {"ast-source", "ast-person"})
        self.assertNotIn("ast-key-only", index["references"])

    def test_deletion_plan_index_is_exactly_equal_to_original_reference_scans(self):
        person, primary = self.add_asset("unit-index-equality", "person")
        self.add_asset("unit-index-equality-peer", "person", path=primary,
            reference={"parent_person_asset_id": person["id"], "version": 2})
        self.repository.mutate(lambda state: next(task for task in state["tasks"] if task["id"] == self.task["id"])
            .update(context={"note": person["id"], "paths": [{"a": str(primary)}],
                "record": {"id": "record-only", "person_asset_id": person["id"]}}))
        state = self.repository.state()
        paths = {row["id"]: self.registry._asset_files(row) for row in state["assets"]
            if row["registry_status"] == "registered"}
        tokens = {row["id"] for row in state["assets"]} | {str(path) for values in paths.values() for path in values}
        index = self.registry._family_context_index(state["tasks"], tokens)
        selected = next(row for row in state["assets"] if row["id"] == person["id"])
        with Session(self.repository.engine) as session:
            original = self.registry._deletion_plan(selected, state, session, check_writers=False, family=True)
            indexed = self.registry._deletion_plan(selected, state, session, check_writers=False, family=True,
                context_task_references=index["references"])
        self.assertEqual(indexed, original)

    def test_plain_text_asset_reference_and_nested_path_never_create_family_edge(self):
        first, path = self.add_asset("unit-note-first")
        unrelated, _ = self.add_asset("unit-note-unrelated")
        self.repository.mutate(lambda state: next(task for task in state["tasks"] if task["id"] == self.task["id"])
            .update(context={"id": "a-note", "note": first["id"], "other_text": unrelated["id"],
                "nested": [{"filename": str(path)}]}))
        plan = self.family_plan([first["id"]])
        self.assertEqual(plan["expanded_asset_ids"], [first["id"]])
        self.assertFalse(any(row["table"] == "task_context" for row in plan["records"]))
        self.assertTrue(any(row["type"] == "task" and row["id"] == self.task["id"] for row in plan["references"]))

    def test_cached_context_record_family_ids_keep_nested_record_edges(self):
        first, _ = self.add_asset("unit-record-first")
        child, _ = self.add_asset("unit-record-child")
        unrelated, _ = self.add_asset("unit-record-unrelated")
        self.repository.mutate(lambda state: next(task for task in state["tasks"] if task["id"] == self.task["id"])
            .update(context={"records": [{"id": "outer-record", "person_asset_id": first["id"],
                "nested": {"id": "inner-record", "output_asset_id": child["id"]}},
                {"id": "note-record", "note": unrelated["id"]}]}))
        plan = self.family_plan([child["id"]])
        self.assertEqual(set(plan["expanded_asset_ids"]), {first["id"], child["id"]})
        self.assertEqual([row["id"] for row in plan["records"] if row["table"] == "task_context"],
            [self.task["id"] + ":outer-record", self.task["id"] + ":inner-record"])

    def test_large_unrelated_history_is_traversed_once_for_many_assets_and_paths(self):
        parent, primary = self.add_asset("unit-history-parent", "person")
        children = [self.add_asset("unit-history-child-" + str(n), "person", path=primary,
            reference={"parent_person_asset_id": parent["id"], "version": n + 2})[0] for n in range(7)]
        state = self.repository.state()
        containers = 0
        for task_number in range(2):
            frames = [CountedHistory(frame=n, metrics=[n / 100, n % 4], annotation="unrelated data " * 8) for n in range(12000)]
            context = CountedHistory(large_history=frames, note=parent["id"], source_paths=[str(primary)])
            state["tasks"].append({**deepcopy(self.task), "id": "unit-synthetic-history-" + str(task_number), "context": context})
            containers += len(frames) + 1
        CountedHistory.value_visits = 0
        with Session(self.repository.engine) as session:
            plan = self.registry._family_plan([children[-1]["id"]], "production", state, session)
        self.assertEqual(set(plan["expanded_asset_ids"]), {parent["id"], *(child["id"] for child in children)})
        self.assertEqual(CountedHistory.value_visits, containers,
            "all task-history dictionaries must be visited once, independent of selected assets and file count")
        targets = [parent["id"], *(child["id"] for child in children), str(primary)]
        histories = state["tasks"][-2:]
        CountedHistory.value_visits = 0
        started = time.perf_counter()
        for token in targets:
            for task in histories:
                self.registry._contains_identifier(task["context"], token)
        legacy_seconds = time.perf_counter() - started
        legacy_visits = CountedHistory.value_visits
        CountedHistory.value_visits = 0
        started = time.perf_counter()
        self.registry._family_context_index(histories, set(targets))
        indexed_seconds = time.perf_counter() - started
        self.assertEqual(CountedHistory.value_visits, containers)
        self.assertEqual(legacy_visits, containers * len(targets))
        print(json.dumps({"fixture": "24k frame history; 8 family assets and 1 path", "legacy_history_visits": legacy_visits,
            "indexed_history_visits": CountedHistory.value_visits, "legacy_reference_seconds": round(legacy_seconds, 6),
            "indexed_context_seconds": round(indexed_seconds, 6)}))

    def test_preview_metadata_is_read_once_per_plan_and_paths_match_old_scan(self):
        first, _ = self.add_asset("unit-preview-first")
        second, _ = self.add_asset("unit-preview-second")
        for asset in (first, second):
            directory = self.settings.storage_root / "diagnostic_previews" / asset["id"]
            directory.mkdir(parents=True)
            (directory / "preview.json").write_text(json.dumps({"inputs": {"asset_id": asset["id"]}}))
            (directory / "frame.png").write_bytes(b"UNIT_PREVIEW")
        metadata_reads = Counter()
        original = Path.read_text

        def observed(path, *args, **kwargs):
            if path.name == "preview.json":
                metadata_reads[str(path)] += 1
            return original(path, *args, **kwargs)

        with patch.object(Path, "read_text", new=observed):
            plan = self.family_plan([first["id"]])
        self.assertEqual(list(metadata_reads.values()), [1, 1])
        old_paths = self.registry._asset_files(first)
        index = self.registry._diagnostic_preview_file_index({first["id"], second["id"]})
        self.assertEqual(self.registry._asset_files(first, diagnostic_preview_index=index), old_paths)
        self.assertEqual(set(row["path"] for row in plan["files"]), {str(path) for path in old_paths})

    def test_malformed_preview_remains_fail_closed_and_missing_preview_is_unchanged(self):
        asset, _ = self.add_asset("unit-preview-invalid")
        directory = self.settings.storage_root / "diagnostic_previews" / "broken"
        directory.mkdir(parents=True)
        metadata = directory / "preview.json"
        for bad in ("INVALID_JSON", "[]", '{"inputs":[]}'):
            metadata.write_text(bad)
            plan = self.family_plan([asset["id"]])
            self.assertFalse(plan["can_delete"], bad)
            self.assertIn("FILE_PLAN_UNVERIFIED", plan["reasons"])
        metadata.unlink()
        self.assertTrue(self.family_plan([asset["id"]])["can_delete"])

    def test_production_visibility_matches_current_conditions_without_copying_contexts(self):
        allowed, _ = self.add_asset("unit-visible-integration")
        history, _ = self.add_asset("unit-hidden-mock")
        self.repository.mutate(lambda state: next(row for row in state["assets"] if row["id"] == history["id"])
            .update(registry_status="mock"))
        state = self.repository.state()
        expected = {row["id"] for row in self.repository._production_state(deepcopy(state))["assets"]}
        self.assertIn(allowed["id"], expected)
        for asset in (allowed, history):
            with Session(self.repository.engine) as session, patch.object(self.repository, "_production_state",
                    side_effect=AssertionError("family visibility must not clone or filter whole histories")):
                if asset["id"] in expected:
                    self.assertTrue(self.registry._family_plan([asset["id"]], "production", state, session)["can_delete"])
                else:
                    with self.assertRaises(HTTPException) as raised:
                        self.registry._family_plan([asset["id"]], "production", state, session)
                    self.assertEqual(raised.exception.status_code, 404)

    def test_indexed_context_reference_still_protects_active_referencing_task(self):
        asset, path = self.add_asset("unit-active-index-source", "source")
        other = {**deepcopy(self.task), "id": "unit-active-reference-task", "context": {"note": asset["id"]}}
        self.repository.mutate(lambda state: (state["tasks"].append(other), state["runs"].append({
            "id": "unit-active-index-run", "task_id": other["id"], "stage": "cutout", "status": "running",
            "progress": 8, "logs": [], "created_at": now(), "provider": "UNIT_TEST_ONLY"})))
        plan = self.family_plan([asset["id"]])
        self.assertIn("RUNNING", plan["reasons"])
        self.assertEqual(self.remove_family(plan).status_code, 409)
        self.assertTrue(path.exists())

    def test_each_new_plan_reindexes_changed_history_and_delete_rechecks_it(self):
        first, first_path = self.add_asset("unit-new-plan-first")
        second, second_path = self.add_asset("unit-new-plan-second")
        old = self.family_plan([first["id"]])
        self.assertEqual(old["expanded_asset_ids"], [first["id"]])
        self.repository.mutate(lambda state: next(task for task in state["tasks"] if task["id"] == self.task["id"])
            .update(context={"new": {"id": "unit-late-family-link", "person_asset_id": first["id"], "output_asset_id": second["id"]}}))
        current = self.family_plan([first["id"]])
        self.assertEqual(set(current["expanded_asset_ids"]), {first["id"], second["id"]})
        self.assertNotEqual(old["fingerprint"], current["fingerprint"])
        response = self.remove_family(old)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"]["code"], "DELETE_PLAN_CHANGED")
        self.assertTrue(first_path.exists())
        self.assertTrue(second_path.exists())


if __name__ == "__main__":
    unittest.main()
