import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

from app.integrations.external_budget import ExternalBudgetExceeded, authorization_status, reserve
from app.integrations.production_service import ProductionService


class ExternalAuthorizationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.directory = self.root / "external_budget"
        self.directory.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def approve(self, identifier, limit, policy=None):
        value = {"id": identifier, "status": "APPROVED", "limits": {"vision": limit}}
        if policy:
            value["limit_policy"] = policy
        (self.directory / "active.json").write_text(json.dumps(value))

    def test_explicit_unlimited_approval_has_no_internal_count_gate(self):
        self.approve("new-unlimited", None, "UNLIMITED_USER_AUTHORIZED")
        for index in range(8):
            reserve(self.root, "vision", f"unit-only-{index}")
        saved = json.loads((self.directory / "new-unlimited.json").read_text())
        self.assertEqual(len(saved["requests"]), 8)
        self.assertEqual({row["status"] for row in saved["requests"]}, {"RESERVED"})

    def test_configured_cloud_policy_lifts_vision_and_prompt_caps_and_keeps_identity(self):
        active = self.directory / "active.json"
        active.write_text(json.dumps({"id": "old", "status": "APPROVED", "limits": {"vision": 1, "prompt": 1, "background": 1},
                                      "task_ids": ["old-task"]}))
        reserve(self.root, "vision", "old-task:original", collector=True)
        reserve(self.root, "prompt", "old-task:original")
        history = self.directory / "old.json"
        historical_bytes = history.read_bytes()
        active_bytes = active.read_bytes()
        policy = self.directory / "_cloud-api" / "configured-cloud-apis.json"
        policy.parent.mkdir()
        policy.write_text(json.dumps({"id": "studio-configured-cloud-api-unlimited", "status": "APPROVED",
                                      "limits": {"vision": None, "prompt": None}, "limit_policy": "UNLIMITED_USER_AUTHORIZED"}))
        self.assertFalse(authorization_status(self.root, "vision", "new-task", collector=True)["ready"])
        configs = self.root / "model-config"
        configs.mkdir()
        for scope in ("collector", "background"):
            (configs / f"{scope}.json").touch()
        service = ProductionService.__new__(ProductionService)
        service.settings = SimpleNamespace(storage_root=self.root)
        self.assertTrue(service._external_authorization("new-task", "prompt")["ready"])
        self.assertEqual(service._external_authorization("new-task", "background")["error_code"], "EXTERNAL_TASK_NOT_AUTHORIZED")
        self.assertFalse(authorization_status(self.root, "vision", "new-task")["ready"])
        for family, collector in (("vision", True), ("prompt", False)):
            status = authorization_status(self.root, family, "new-task", collector=collector)
            self.assertTrue(status["ready"])
            self.assertIsNone(status["remaining"])
            with self.assertRaisesRegex(ExternalBudgetExceeded, "UNKNOWN_EXTERNAL_REQUEST"):
                reserve(self.root, family, "old-task:original", collector=collector)
            for ordinal in range(3):
                reserve(self.root, family, f"new-task:{ordinal}", collector=collector)
            with self.assertRaisesRegex(ExternalBudgetExceeded, "UNKNOWN_EXTERNAL_REQUEST"):
                reserve(self.root, family, "new-task:0", collector=collector)
            ledger = self.directory / "_cloud-api" / family / "studio-configured-cloud-api-unlimited.json"
            self.assertEqual(len(json.loads(ledger.read_text())["requests"]), 3)
        self.assertEqual(history.read_bytes(), historical_bytes)
        self.assertEqual(active.read_bytes(), active_bytes)

    def test_prompt_only_task_scope_never_authorizes_background_or_other_tasks(self):
        value = {"id":"stage-only", "status":"APPROVED", "limits":{"prompt":2,"background":1},
            "task_ids":["old-task"], "task_ids_by_family":{"prompt":["old-task","task-A","task-B"]}}
        (self.directory/"active.json").write_text(json.dumps(value))
        for task in ("task-A","task-B"):
            self.assertTrue(authorization_status(self.root,"prompt",task)["ready"])
            self.assertEqual(authorization_status(self.root,"background",task)["error_code"],"EXTERNAL_TASK_NOT_AUTHORIZED")
            with self.assertRaisesRegex(ExternalBudgetExceeded,"EXTERNAL_TASK_NOT_AUTHORIZED"):
                reserve(self.root,"background",task+":BG01")
            reserve(self.root,"prompt",task+":original")
        self.assertTrue(authorization_status(self.root,"background","old-task")["ready"])
        self.assertFalse(authorization_status(self.root,"prompt","task-C")["ready"])
        value["id"]="stage-only-new-approval"
        (self.directory/"active.json").write_text(json.dumps(value))
        with self.assertRaisesRegex(ExternalBudgetExceeded,"UNKNOWN_EXTERNAL_REQUEST"):
            reserve(self.root,"prompt","task-A:original")

    def test_invalid_family_scope_fails_closed(self):
        for scopes in ([], {"prompt":"all"}, {"prompt":[None]}, {"unknown":["task-A"]}):
            value={"id":"invalid-scope","status":"APPROVED","limits":{"prompt":1},
                "task_ids":["task-A"],"task_ids_by_family":scopes}
            (self.directory/"active.json").write_text(json.dumps(value))
            self.assertFalse(authorization_status(self.root,"prompt","task-A")["ready"])
            with self.assertRaises(ExternalBudgetExceeded):
                reserve(self.root,"prompt","task-A:original")

    def approve_unlimited_collector(self):
        value = {"id": "collector-unlimited", "status": "APPROVED", "limits": {"vision": None},
            "limit_policy": "UNLIMITED_USER_AUTHORIZED"}
        (self.directory / "collector-vision.json").write_text(json.dumps(value))

    def test_dedicated_collector_authorization_has_no_count_or_task_limit(self):
        value = {"id": "previous-batch-only", "status": "APPROVED", "limits": {"vision": 100},
            "task_ids": ["old-task"]}
        (self.directory / "active.json").write_text(json.dumps(value))
        self.approve_unlimited_collector()
        active_before = (self.directory / "active.json").read_bytes()
        for index in range(128):
            kind = "reference" if index % 2 else "semantic"
            reserve(self.root, "vision", f"new-task-{index}:{kind}:input-sha", collector=True)
        saved = json.loads((self.directory / "collector-unlimited.json").read_text())
        self.assertEqual(len(saved["requests"]), 128)
        self.assertEqual(len({row["request_key"] for row in saved["requests"]}), 128)
        self.assertEqual({row["family"] for row in saved["requests"]}, {"vision"})
        self.assertFalse((self.directory / "previous-batch-only.json").exists())
        self.assertEqual((self.directory / "active.json").read_bytes(), active_before)

    def test_dedicated_collector_authorization_preserves_old_unknown_request_guard(self):
        self.approve("previous-one", 1)
        reserve(self.root, "vision", "task-A:reference:original-input")
        previous = (self.directory / "previous-one.json").read_bytes()
        self.approve_unlimited_collector()
        with self.assertRaisesRegex(ExternalBudgetExceeded, "UNKNOWN_EXTERNAL_REQUEST"):
            reserve(self.root, "vision", "task-A:reference:original-input", collector=True)
        self.assertEqual((self.directory / "previous-one.json").read_bytes(), previous)
        self.assertFalse((self.directory / "collector-unlimited.json").exists())
        reserve(self.root, "vision", "task-A:semantic:new-input", collector=True)
        with self.assertRaisesRegex(ExternalBudgetExceeded, "UNKNOWN_EXTERNAL_REQUEST"):
            reserve(self.root, "vision", "task-A:semantic:new-input", collector=True)
        saved = json.loads((self.directory / "collector-unlimited.json").read_text())
        self.assertEqual(len(saved["requests"]), 1)

    def test_dedicated_collector_authorization_does_not_authorize_other_families(self):
        self.approve_unlimited_collector()
        for family in ("prompt", "background"):
            self.assertFalse(authorization_status(self.root, family, "task-A", collector=True)["ready"])
            with self.assertRaisesRegex(ExternalBudgetExceeded, "EXTERNAL_AUTHORIZATION_REQUIRED"):
                reserve(self.root, family, "task-A:input:BG01", collector=True)
        value = {"id": "one-background", "status": "APPROVED", "limits": {"prompt": 1, "background": 1},
            "task_ids": ["task-A"]}
        (self.directory / "active.json").write_text(json.dumps(value))
        for family in ("prompt", "background"):
            with self.assertRaisesRegex(ExternalBudgetExceeded, "EXTERNAL_TASK_NOT_AUTHORIZED"):
                reserve(self.root, family, "task-B:input:BG01", collector=True)
            reserve(self.root, family, "task-A:input:BG01", collector=True)
            with self.assertRaisesRegex(ExternalBudgetExceeded, "EXTERNAL_BUDGET_EXHAUSTED"):
                reserve(self.root, family, "task-A:input:BG02", collector=True)
        saved = json.loads((self.directory / "one-background.json").read_text())
        self.assertEqual(len(saved["requests"]), 2)
        self.assertFalse((self.directory / "collector-unlimited.json").exists())

    def test_dedicated_collector_authorization_probe_is_read_only_and_unlimited(self):
        self.approve("outdated-limit", 0)
        self.approve_unlimited_collector()
        before = {path.name: path.read_bytes() for path in self.directory.iterdir()}
        result = authorization_status(self.root, "vision", "any-new-task", collector=True)
        self.assertTrue(result["ready"])
        self.assertEqual(result["authorization_id"], "collector-unlimited")
        self.assertEqual((result["limit"], result["reserved"], result["remaining"]), (None, 0, None))
        self.assertEqual(result["paid_requests_submitted"], 0)
        self.assertEqual({path.name: path.read_bytes() for path in self.directory.iterdir()}, before)

    def test_dedicated_collector_authorization_serializes_duplicate_reservations(self):
        self.approve_unlimited_collector()
        def attempt(_index):
            try:
                reserve(self.root, "vision", "task-A:reference:identical-input", collector=True)
            except ExternalBudgetExceeded as error:
                return str(error).split(":", 1)[0]
            return "RESERVED"
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(attempt, range(16)))
        self.assertEqual(results.count("RESERVED"), 1)
        self.assertEqual(results.count("UNKNOWN_EXTERNAL_REQUEST"), 15)
        saved = json.loads((self.directory / "collector-unlimited.json").read_text())
        self.assertEqual(len(saved["requests"]), 1)

    def test_dedicated_collector_authorization_does_not_relax_default_vision_calls(self):
        value = {"id": "generic-one", "status": "APPROVED", "limits": {"vision": 1}, "task_ids": ["task-A"]}
        (self.directory / "active.json").write_text(json.dumps(value))
        self.approve_unlimited_collector()
        self.assertEqual(authorization_status(self.root, "vision", "task-B")["error_code"], "EXTERNAL_TASK_NOT_AUTHORIZED")
        with self.assertRaisesRegex(ExternalBudgetExceeded, "EXTERNAL_TASK_NOT_AUTHORIZED"):
            reserve(self.root, "vision", "task-B:reference:input")
        reserve(self.root, "vision", "task-A:reference:input")
        self.assertEqual(authorization_status(self.root, "vision", "task-A")["error_code"], "EXTERNAL_BUDGET_EXHAUSTED")
        with self.assertRaisesRegex(ExternalBudgetExceeded, "EXTERNAL_BUDGET_EXHAUSTED"):
            reserve(self.root, "vision", "task-A:semantic:input")
        reserve(self.root, "vision", "task-B:reference:input", collector=True)
        generic = json.loads((self.directory / "generic-one.json").read_text())
        collector = json.loads((self.directory / "collector-unlimited.json").read_text())
        self.assertEqual(len(generic["requests"]), 1)
        self.assertEqual(len(collector["requests"]), 1)

    def test_collector_only_scope_in_active_does_not_authorize_generic_vision(self):
        value = {"id": "collector-only-scope", "status": "APPROVED", "limits": {"vision": None},
            "limit_policy": "UNLIMITED_USER_AUTHORIZED", "scope": "COLLECTOR_PRODUCT_AND_SEMANTIC_ANALYSIS_ONLY"}
        (self.directory / "active.json").write_text(json.dumps(value))
        for dedicated in (False, True):
            with self.subTest(dedicated=dedicated):
                if dedicated:
                    (self.directory / "collector-vision.json").write_text(json.dumps(value))
                probe = authorization_status(self.root, "vision", "task-A")
                self.assertFalse(probe["ready"])
                self.assertEqual(probe["error_code"], "EXTERNAL_AUTHORIZATION_REQUIRED")
                with self.assertRaisesRegex(ExternalBudgetExceeded, "EXTERNAL_AUTHORIZATION_REQUIRED"):
                    reserve(self.root, "vision", f"generic-task:{dedicated}")
                self.assertTrue(authorization_status(self.root, "vision", "task-A", collector=True)["ready"])
                reserve(self.root, "vision", f"collector-task:{dedicated}", collector=True)
                for family in ("prompt", "background"):
                    self.assertFalse(authorization_status(self.root, family, "task-A", collector=True)["ready"])
                    with self.assertRaisesRegex(ExternalBudgetExceeded, "EXTERNAL_AUTHORIZATION_REQUIRED"):
                        reserve(self.root, family, f"collector-task:{dedicated}", collector=True)
        saved = json.loads((self.directory / "collector-only-scope.json").read_text())
        self.assertEqual(len(saved["requests"]), 2)
        self.assertTrue(all(row["request_key"].startswith("collector-task:") for row in saved["requests"]))

    def test_prompt_and_background_approval_is_scoped_to_one_real_task(self):
        value = {"id": "bounded-one-task", "status": "APPROVED", "limits": {"prompt": 1, "background": 1},
            "task_ids": ["task-A"]}
        (self.directory / "active.json").write_text(json.dumps(value))
        for family in ("prompt", "background"):
            with self.assertRaisesRegex(ExternalBudgetExceeded, "EXTERNAL_TASK_NOT_AUTHORIZED"):
                reserve(self.root, family, "task-B:input-hash")
            reserve(self.root, family, "task-A:input-hash:BG01")
            with self.assertRaisesRegex(ExternalBudgetExceeded, "EXTERNAL_BUDGET_EXHAUSTED"):
                reserve(self.root, family, "task-A:input-hash:BG02")
        saved = json.loads((self.directory / "bounded-one-task.json").read_text())
        self.assertEqual(len(saved["requests"]), 2)

    def test_unknown_request_cannot_be_repeated_after_changing_authorization(self):
        self.approve("old-limited", 1)
        reserve(self.root, "vision", "same-paid-request")
        self.approve("new-unlimited", None, "UNLIMITED_USER_AUTHORIZED")
        with self.assertRaisesRegex(ExternalBudgetExceeded, "UNKNOWN_EXTERNAL_REQUEST"):
            reserve(self.root, "vision", "same-paid-request")
        self.assertFalse((self.directory / "new-unlimited.json").exists())
        self.assertEqual(len(json.loads((self.directory / "old-limited.json").read_text())["requests"]), 1)

    def test_bounded_approval_and_unauthorized_null_still_fail_closed(self):
        self.approve("old-limited", 1)
        reserve(self.root, "vision", "first")
        with self.assertRaisesRegex(ExternalBudgetExceeded, "EXTERNAL_BUDGET_EXHAUSTED"):
            reserve(self.root, "vision", "second")
        self.approve("invalid-unlimited", None)
        with self.assertRaisesRegex(ExternalBudgetExceeded, "EXTERNAL_AUTHORIZATION_REQUIRED"):
            reserve(self.root, "vision", "second")
        with self.assertRaisesRegex(ExternalBudgetExceeded, "EXTERNAL_AUTHORIZATION_REQUIRED"):
            reserve(self.root, "background", "second")

    def test_ten_tasks_cannot_exceed_six_total_product_and_semantic_requests(self):
        self.approve("bounded-six", 6)
        sent, blocked = [], []
        for index in range(10):
            kind = "reference" if index % 2 == 0 else "semantic"
            key = f"task-{index}:{kind}:input-sha"
            try:
                reserve(self.root, "vision", key)
            except ExternalBudgetExceeded as error:
                self.assertTrue(str(error).startswith("EXTERNAL_BUDGET_EXHAUSTED"))
                blocked.append(key)
            else:
                sent.append(key)
        self.assertEqual((len(sent), len(blocked)), (6, 4))
        saved = json.loads((self.directory / "bounded-six.json").read_text())
        self.assertEqual(len(saved["requests"]), 6)

    def test_authorization_probe_is_read_only_before_and_after_reservation(self):
        value = {"id": "bounded-one-hundred", "status": "APPROVED", "limits": {"vision": 100}, "task_ids": ["task-A"]}
        (self.directory / "active.json").write_text(json.dumps(value))
        before = {path.name: path.read_bytes() for path in self.directory.iterdir()}
        for _ in range(3):
            result = authorization_status(self.root, "vision", "task-A")
            self.assertTrue(result["ready"])
            self.assertEqual((result["limit"], result["reserved"], result["remaining"]), (100, 0, 100))
            self.assertEqual(result["paid_requests_submitted"], 0)
        self.assertEqual({path.name: path.read_bytes() for path in self.directory.iterdir()}, before)
        reserve(self.root, "vision", "task-A:reference:one")
        before = {path.name: path.read_bytes() for path in self.directory.iterdir()}
        result = authorization_status(self.root, "vision", "task-A")
        self.assertEqual((result["reserved"], result["remaining"]), (1, 99))
        self.assertEqual({path.name: path.read_bytes() for path in self.directory.iterdir()}, before)

    def test_authorization_probe_enforces_scope_family_and_exhaustion(self):
        value = {"id": "scope-and-limit", "status": "APPROVED", "limits": {"vision": 1}, "task_ids": ["task-A"]}
        (self.directory / "active.json").write_text(json.dumps(value))
        self.assertEqual(authorization_status(self.root, "vision", "task-B")["error_code"], "EXTERNAL_TASK_NOT_AUTHORIZED")
        self.assertEqual(authorization_status(self.root, "background", "task-A")["error_code"], "EXTERNAL_AUTHORIZATION_REQUIRED")
        reserve(self.root, "vision", "task-A:reference:one")
        exhausted = authorization_status(self.root, "vision", "task-A")
        self.assertFalse(exhausted["ready"])
        self.assertEqual(exhausted["error_code"], "EXTERNAL_BUDGET_EXHAUSTED")
        self.assertEqual((exhausted["reserved"], exhausted["remaining"]), (1, 0))

    def test_authorization_probe_missing_storage_and_broken_ledger_never_repairs_or_reserves(self):
        absent = self.root / "absent-storage"
        self.assertFalse(authorization_status(absent, "vision", "task-A")["ready"])
        self.assertFalse(absent.exists())
        self.approve("bounded-one", 1)
        (self.directory / "broken.json").write_text("incomplete-ledger")
        before = {path.name: path.read_bytes() for path in self.directory.iterdir()}
        self.assertFalse(authorization_status(self.root, "vision", "task-A")["ready"])
        self.assertEqual({path.name: path.read_bytes() for path in self.directory.iterdir()}, before)

    def test_authorization_probe_invalid_authorizations_fail_closed_without_writes(self):
        invalid = [None, {}, {"status": "PENDING", "limits": {"vision": 100}},
            {"status": "APPROVED", "limits": {"vision": 100}},
            {"id": "", "status": "APPROVED", "limits": {"vision": 100}},
            {"id": 123, "status": "APPROVED", "limits": {"vision": 100}},
            {"id": "bad", "status": "APPROVED", "limits": []},
            {"id": "bad", "status": "APPROVED", "limits": {"vision": True}},
            {"id": "bad", "status": "APPROVED", "limits": {"vision": -1}},
            {"id": "bad", "status": "APPROVED", "limits": {"vision": "100"}},
            {"id": "bad", "status": "APPROVED", "limits": {"vision": None}},
            {"id": "bad", "status": "APPROVED", "limits": {"vision": 100}, "task_ids": "task-A"},
            {"id": "bad", "status": "APPROVED", "limits": {"vision": 100}, "task_ids": [123]}]
        for value in invalid:
            with self.subTest(value=value):
                (self.directory / "active.json").write_text(json.dumps(value))
                before = {path.name: path.read_bytes() for path in self.directory.iterdir()}
                result = authorization_status(self.root, "vision", "task-A")
                self.assertFalse(result["ready"])
                self.assertEqual(result["error_code"], "EXTERNAL_AUTHORIZATION_REQUIRED")
                self.assertEqual({path.name: path.read_bytes() for path in self.directory.iterdir()}, before)
        (self.directory / "active.json").write_text("not-json")
        self.assertFalse(authorization_status(self.root, "vision", "task-A")["ready"])
        (self.directory / "active.json").unlink()
        self.assertFalse(authorization_status(self.root, "vision", "task-A")["ready"])
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_one_hundred_limit_is_enforced_atomically_after_read_only_probe(self):
        self.approve("parallel-one-hundred", 100)
        self.assertTrue(authorization_status(self.root, "vision")["ready"])
        def attempt(index):
            kind = "reference" if index % 2 else "semantic"
            try:
                reserve(self.root, "vision", f"task-{index}:{kind}:input")
            except ExternalBudgetExceeded as error:
                return str(error)
            return "RESERVED"
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(attempt, range(112)))
        self.assertEqual(results.count("RESERVED"), 100)
        self.assertEqual(results.count("EXTERNAL_BUDGET_EXHAUSTED:vision"), 12)
        saved = json.loads((self.directory / "parallel-one-hundred.json").read_text())
        self.assertEqual(len(saved["requests"]), 100)
        self.assertEqual(len({row["request_key"] for row in saved["requests"]}), 100)
        self.assertFalse(authorization_status(self.root, "vision")["ready"])
