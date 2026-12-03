import ast
import hashlib
import json
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import test_first_composition_gate as fixtures
from app.domain import find
from app.integrations.asset_registry import file_hash
from app.integrations.completed_videos import CompletedVideoArchive, LEGACY_PASS_POLICY, PERSON_APPROVAL_POLICY


class VideoFusionCompletionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixtures.FirstCompositionGateTests.asyncSetUp(self)
        self.task_id = "unit-task"
        self.person["status"] = "approved"
        self.person["source_system"] = "VideoFusionStudio"
        self.person["legacy_reference"]["videofusion_handoff"] = {
            "schema": "videofusion.person-approved.v1",
            "handoff_id": "a" * 64, "source_asset_id": self.source["id"],
            "source_sha256": self.source["sha256"], "bound_source_sha256": self.source["sha256"],
            "registered_rgb_sha256": self.person["sha256"],
            "registered_alpha_sha256": self.person["legacy_reference"]["alpha_sha256"],
        }
        self.policy = {
            "schema": "factory.videofusion-policy.v1", "person_asset_id": self.person["id"],
            "source_asset_id": self.source["id"], "source_sha256": self.source["sha256"], "person_review_id": "vf-review",
            "cutout_review": "HUMAN_REQUIRED", "composition_review": PERSON_APPROVAL_POLICY, "handoff_id": "a" * 64,
        }
        def set_up(state):
            find(state, "assets", self.person["id"]).update(self.person)
            task = find(state, "tasks", self.task_id)
            task.update(status="RUNNING", execution_mode="integration")
            task["context"]["production"].update(current_person_asset_id=self.person["id"],
                                                  videofusion_policy=self.policy, batch_id="unit-batch")
            task["context"]["person_serial_queues"] = [{
                "id": "vf-queue", "status": "ACTIVE", "cursor": 0, "completed": [],
                "items": [{"task_id": self.task_id, "person_asset_id": self.person["id"]}],
            }]
            state["batches"] = [{
                "id": "unit-batch", "status": "RUNNING", "task_ids": [self.task_id], "active_task_id": self.task_id,
                "items": [{"task_id": self.task_id, "status": "RUNNING", "stage": "compose"}],
            }]
            state["reviews"][0].update(id="vf-review")
            state["audits"] = [{"task_id": self.task_id, "action": "review.approve", "entity_id": "vf-review"}]
        self.repository.mutate(set_up)
        self.service._serial_guard = lambda *_: None  # Tested separately with SQLite in serial queue tests.
        self.service._saved_context = AsyncMock(return_value=(self.source, {}))
        self.service._external_authorization_hold = lambda _: None

    content = fixtures.FirstCompositionGateTests.content
    make_asset = fixtures.FirstCompositionGateTests.make_asset
    asset = fixtures.FirstCompositionGateTests.asset
    quality = fixtures.FirstCompositionGateTests.quality

    async def video_stage(self, batch_id, task_id, stage, context, prompt=None):
        result = await fixtures.FirstCompositionGateTests.video_stage(self, batch_id, task_id, stage, context, prompt)
        if stage == "compose" and result["status"] == "READY":
            def save_path(state):
                composition = find(state, "assets", f'unit-compose-{prompt["ordinal"]:02d}')
                old = Path(composition["storage_path"])
                path = old.with_suffix(".mp4")
                old.replace(path)
                composition.update(storage_path=str(path), external_path=str(path))
            self.repository.mutate(save_path)
        return result

    async def pipeline(self):
        await self.service._task("unit-batch", self.task_id)

    async def test_approval_to_twenty_without_new_review_then_archive(self):
        with patch("app.integrations.production_service.now", return_value="2026-11-12T20:00:00+00:00"):
            await self.pipeline()
        state = self.repository.state()
        task = state["tasks"][0]
        self.assertEqual(task["status"], "COMPLETED")
        self.assertEqual(task["context"]["production"]["first_composition"]["human_review"], "NOT_REQUIRED")
        self.assertEqual([(r["asset_id"], r["status"]) for r in state["reviews"]], [(self.person["id"], "approved")])
        self.assertEqual(self.calls, [(stage, ordinal) for ordinal in range(1, 21) for stage in ("background", "compose")])
        self.assertEqual(state["batches"][0]["status"], "COMPLETED")
        self.assertFalse(self.service._first_review_approved(self.task_id, self.person))
        self.assertTrue(self.service._first_composition_release_allowed(self.task_id, self.person))

        archive = CompletedVideoArchive(self.repository, self.root, self.root / "completed")
        self.assertFalse(list(archive.root.glob("**/*.mp4")))
        archive.reconcile()
        month = archive.root / "2026-11"
        self.assertEqual(len(list(month.iterdir())), 20)
        self.assertTrue(all(path.suffix == ".mp4" for path in month.iterdir()))
        self.assertEqual(len(list(archive.receipts.glob("*.json"))), 1)
        copied = {path: path.stat().st_mtime_ns for path in month.iterdir()}
        archive.reconcile()
        self.assertEqual(copied, {path: path.stat().st_mtime_ns for path in month.iterdir()})

        first = task["context"]["production"]["first_composition"]
        Path(first["quality_report_path"]).write_text("{}")
        self.assertFalse(self.service._first_composition_release_allowed(self.task_id, self.person))

    async def test_alpha_passed_automatic_receipt_to_twenty_then_monthly_archive(self):
        handoff, version, receipt_sha, entry_sha = "a" * 64, "b" * 64, "c" * 64, "d" * 64
        reference = self.person["legacy_reference"]
        proof = {
            "schema": "videofusion.person-automatic.v1", "packet_schema": "videofusion.person-automatic.v1",
            "policy_id": "jianying-fine-export-v1", "decision_type": "AUTOMATIC_EXPORT_POLICY",
            "human_review": "NOT_REQUIRED", "handoff_id": handoff, "source_handoff_id": handoff,
            "approval_version_id": version, "packet_sha256": receipt_sha, "source_entry_sha256": entry_sha,
            "source_asset_id": self.source["id"], "source_sha256": self.source["sha256"],
            "bound_source_sha256": self.source["sha256"], "registered_rgb_sha256": self.person["sha256"],
            "registered_alpha_sha256": reference["alpha_sha256"], "rgba_sha256": "e" * 64,
            "alpha_quality": {"schema": "videofusion.alpha-quality-gate.v1", "status": "passed", "passed": True,
                              "frames": 3, "transparent_frames": 1, "opaque_frames": 2,
                              "mean_foreground_coverage": 0.5, "source_sha256": self.source["sha256"],
                              "result_sha256": "e" * 64, "person_rgba_sha256": "e" * 64},
        }
        policy = {"schema": "factory.videofusion-policy.v2", "policy_id": "jianying-fine-export-v1",
                  "handoff_id": handoff, "approval_version_id": version, "receipt_sha256": receipt_sha,
                  "source_entry_sha256": entry_sha, "person_asset_id": self.person["id"],
                  "source_asset_id": self.source["id"], "source_sha256": self.source["sha256"],
                  "cutout_review": "AUTOMATIC_ALPHA_PASSED",
                  "composition_review": "AUTOMATIC_AFTER_VERIFIED_ALPHA_GATE"}
        authorization = {"schema": "factory.videofusion-automatic-production.v1",
                         "policy_id": "jianying-fine-export-v1", "handoff_id": handoff,
                         "approval_version_id": version, "receipt_sha256": receipt_sha,
                         "source_entry_sha256": entry_sha, "task_id": self.task_id,
                         "person_asset_id": self.person["id"], "source_asset_id": self.source["id"],
                         "source_sha256": self.source["sha256"], "stages": ["prompt", "background"],
                         "status": "AUTHORIZED"}
        def switch_to_automatic(state):
            person = find(state, "assets", self.person["id"])
            person.update(status="READY", source_system="VideoFusionStudio")
            person["legacy_reference"]["videofusion_handoff"] = proof
            task = find(state, "tasks", self.task_id)
            production = task["context"]["production"]
            production.update(videofusion_policy=policy, automatic_production_authorized=authorization,
                              automatic_alpha_passed=True)
            task["context"]["person_serial_queues"][0]["items"][0].update(
                automatic_videofusion_receipt_id=version, manual_review_id=None, ordinary_review_id=None)
            state["reviews"][0].update(status="superseded", issues=["AUTOMATIC_ALPHA_RECEIPT"],
                                       note="non-human alpha receipt")
            state["audits"] = [{"task_id": self.task_id, "action": "videofusion.person_auto_imported",
                                "entity_id": version, "message": json.dumps({"asset_id": self.person["id"],
                                "review_id": None, "packet_sha256": receipt_sha,
                                "status": "AUTOMATIC_ALPHA_PASSED", "approval_version_id": version,
                                "handoff_id": handoff, "source_entry_sha256": entry_sha,
                                "policy_id": "jianying-fine-export-v1"})}]
        self.repository.mutate(switch_to_automatic)
        await self.pipeline()
        state = self.repository.state()
        task = find(state, "tasks", self.task_id)
        self.assertEqual(task["status"], "COMPLETED")
        self.assertEqual(task["context"]["production"]["first_composition"]["geometry_status"], "PASS")
        self.assertEqual(task["context"]["person_serial_queues"][0]["completed"][0]["approval_version_id"], version)
        self.assertFalse(any(row["action"] == "review.approve" for row in state["audits"]))
        archive = CompletedVideoArchive(self.repository, self.root, self.root / "completed")
        archive.reconcile()
        self.assertEqual(len(list((archive.root / "2026-11").glob("*.mp4"))), 20)

    async def test_exact_approval_accepts_diagnostic_fail_without_fabricating_pass(self):
        self.repository.mutate(lambda s: s.update(quality_assessments=[], runs=[]))
        self.failure = ("quality", None, "FAIL", "QUALITY_GEOMETRY_FAIL")
        await self.pipeline()
        state = self.repository.state()
        first = state["tasks"][0]["context"]["production"]["first_composition"]
        self.assertEqual(state["tasks"][0]["status"], "COMPLETED")
        self.assertEqual((first["status"], first["geometry_status"], first["person_quality_acceptance"]),
                         ("VERIFIED", "FAIL", "HUMAN_APPROVAL"))
        self.assertEqual(first["person_quality_review_id"], "vf-review")
        self.assertEqual([q["status"] for q in state["quality_assessments"]], ["FAIL"])
        self.assertEqual([(r["asset_id"], r["status"]) for r in state["reviews"]], [(self.person["id"], "approved")])
        self.assertEqual(self.calls[1:], [(stage, ordinal) for ordinal in range(1, 21) for stage in ("background", "compose")])

        archive = CompletedVideoArchive(self.repository, self.root, self.root / "completed")
        path = Path(first["quality_report_path"])
        original = path.read_bytes()
        path.write_text("{}")
        self.assertFalse(self.service._first_composition_release_allowed(self.task_id, self.person))
        with self.assertLogs("app.integrations.completed_videos", "WARNING"):
            archive.reconcile()
        self.assertFalse(archive.root.exists())
        path.write_bytes(original)
        archive.reconcile()
        self.assertEqual(len(list(archive.root.glob("????-??/*.mp4"))), 20)

    async def test_automatic_policy_never_accepts_geometry_fail(self):
        self.repository.mutate(lambda state: find(state, "tasks", self.task_id)["context"]["production"]
                               ["videofusion_policy"].update(schema="factory.videofusion-policy.v2",
                                                               composition_review="AUTOMATIC_AFTER_VERIFIED_ALPHA_GATE"))
        self.assertFalse(self.service._videofusion_person_quality_accepted(
            self.task_id, self.person, {"status": "FAIL"}))

    async def test_unknown_quality_blocks_all_paid_stages_even_after_person_approval(self):
        self.repository.mutate(lambda s: s.update(quality_assessments=[], runs=[]))
        self.failure = ("quality", None, "UNKNOWN", "QUALITY_DECODE_FAILED")
        await self.pipeline()
        self.assertEqual(self.calls, [("quality", None)])
        self.assertEqual(self.repository.state()["tasks"][0]["context"]["production"]["waiting"]["reason"],
                         "VIDEOFUSION_PERSON_QUALITY_NOT_PASS")

    async def test_legacy_pass_policy_is_unchanged(self):
        self.repository.mutate(lambda s: s.update(quality_assessments=[], runs=[]))
        self.repository.mutate(lambda s: s["tasks"][0]["context"]["production"]["videofusion_policy"].update(
            composition_review=LEGACY_PASS_POLICY))
        self.failure = ("quality", None, "FAIL", "QUALITY_GEOMETRY_FAIL")
        await self.pipeline()
        self.assertEqual(self.calls, [("quality", None)])
        self.assertEqual(self.repository.state()["tasks"][0]["context"]["production"]["waiting"]["reason"],
                         "VIDEOFUSION_PERSON_QUALITY_NOT_PASS")

    async def test_unresolved_background_stops_at_exact_ordinal_and_never_archives(self):
        self.failure = ("background", 2, "UNKNOWN", "UNKNOWN_EXTERNAL_REQUEST")
        await self.pipeline()
        self.assertEqual(self.calls, [("background", 1), ("compose", 1), ("background", 2)])
        archive = CompletedVideoArchive(self.repository, self.root, self.root / "completed")
        archive.reconcile()
        self.assertFalse(archive.root.exists())

    async def test_archive_rejects_tampered_output_and_resumes_from_same_receipt(self):
        await self.pipeline()
        tampered = self.root / "unit-compose-20.mp4"
        original = tampered.read_bytes()
        tampered.write_bytes(b"changed")
        archive = CompletedVideoArchive(self.repository, self.root, self.root / "completed")
        with self.assertLogs("app.integrations.completed_videos", "WARNING"):
            archive.reconcile()
        self.assertEqual(list(archive.root.glob("????-??/*.mp4")), [])
        self.assertEqual(list(archive.receipts.glob("*.json")), [])
        tampered.write_bytes(original)
        archive.reconcile()
        self.assertEqual(len(list(archive.root.glob("????-??/*.mp4"))), 20)

    async def test_compose_worker_checks_both_import_and_original_hashes(self):
        # The active Factory/VideoFusion renderer owns this binding check.
        # It must not depend on the retired Comfy cutout worker.
        from app.integrations.media_contract import composition_mother_identity

        identity = composition_mother_identity
        reference = self.person["legacy_reference"]
        proof = reference["videofusion_handoff"]
        proof.update(input_rgb_sha256=hashlib.sha256(b"vf rgb before conversion").hexdigest(),
                     input_alpha_sha256=hashlib.sha256(b"vf alpha before conversion").hexdigest())
        manifest = Path(reference["manifest_path"])
        manifest.write_text(json.dumps({"source_sha256": proof["input_rgb_sha256"], "rgb_sha256": self.person["sha256"],
            "alpha_sha256": reference["alpha_sha256"], "alpha_source_sha256": proof["input_alpha_sha256"],
            "full_decode_verified": True, "workflow_source": "videofusion_studio", "videofusion_handoff": proof,
            "bound_source_asset_id": self.source["id"], "bound_source_sha256": self.source["sha256"],
            "bound_source_path": self.source["storage_path"]}))
        reference.update(manifest_sha256=file_hash(manifest), source_asset_id=self.source["id"])
        self.assertEqual(identity(self.person, reference, {"audio": []}), {"source_sha256": self.source["sha256"], "audio": {"source": None}})
        Path(self.source["storage_path"]).write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "composition_videofusion_source_binding_mismatch"):
            identity(self.person, reference, {"audio": []})

    async def test_compose_worker_accepts_verified_automatic_handoff(self):
        from app.integrations.media_contract import composition_mother_identity

        reference = self.person["legacy_reference"]
        proof = reference["videofusion_handoff"]
        input_rgb = hashlib.sha256(b"vf automatic rgb before conversion").hexdigest()
        input_alpha = hashlib.sha256(b"vf automatic alpha before conversion").hexdigest()
        rgba = "e" * 64
        proof.update(
            schema="videofusion.person-automatic.v1",
            packet_schema="videofusion.person-automatic.v1",
            policy_id="jianying-fine-export-v1",
            decision_type="AUTOMATIC_EXPORT_POLICY",
            human_review="NOT_REQUIRED",
            source_handoff_id=proof["handoff_id"],
            approval_version_id="b" * 64,
            packet_sha256="c" * 64,
            source_entry_sha256="d" * 64,
            rgba_sha256=rgba,
            input_rgb_sha256=input_rgb,
            input_alpha_sha256=input_alpha,
            registered_rgb_sha256=self.person["sha256"],
            registered_alpha_sha256=reference["alpha_sha256"],
            alpha_quality={
                "schema": "videofusion.alpha-quality-gate.v1", "status": "passed", "passed": True,
                "frames": 3, "transparent_frames": 0, "opaque_frames": 0,
                "mean_foreground_coverage": 0.5, "source_sha256": self.source["sha256"],
                "result_sha256": rgba, "person_rgba_sha256": rgba,
                "person_rgb_sha256": self.person["sha256"],
                "person_alpha_sha256": reference["alpha_sha256"],
            },
        )
        manifest = Path(reference["manifest_path"])
        manifest.write_text(json.dumps({"source_sha256": input_rgb, "rgb_sha256": self.person["sha256"],
            "alpha_sha256": reference["alpha_sha256"], "alpha_source_sha256": input_alpha,
            "full_decode_verified": True, "workflow_source": "videofusion_studio", "videofusion_handoff": proof,
            "bound_source_asset_id": self.source["id"], "bound_source_sha256": self.source["sha256"],
            "bound_source_path": self.source["storage_path"]}))
        reference.update(manifest_sha256=file_hash(manifest), source_asset_id=self.source["id"])
        self.assertEqual(
            composition_mother_identity(self.person, reference, {"audio": []}),
            {"source_sha256": self.source["sha256"], "audio": {"source": None}},
        )

    async def test_automatic_quality_fail_releases_serial_cursor_for_next_task(self):
        def setup_auto_queue(state):
            task = find(state, "tasks", self.task_id)
            task["context"]["production"]["videofusion_policy"].update(
                schema="factory.videofusion-policy.v2",
                composition_review="AUTOMATIC_AFTER_VERIFIED_ALPHA_GATE",
            )
            group = task["context"]["person_serial_queues"][0]
            group["automatic"] = True
            group["items"].append({"task_id": "tsk-next", "person_asset_id": "ast-next"})
        self.repository.mutate(setup_auto_queue)
        self.service._release_serial_quality_blocked(self.task_id, self.person, {"status": "FAIL"})
        group = self.repository.state()["tasks"][0]["context"]["person_serial_queues"][0]
        self.assertEqual(group["cursor"], 1)
        self.assertEqual(group["status"], "ACTIVE")
        self.assertEqual(group["skipped"][0]["task_id"], self.task_id)
