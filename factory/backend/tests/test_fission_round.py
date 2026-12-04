import asyncio
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BACKEND_ROOT = Path(__file__).resolve().parents[1]
STUDIO_ROOT = BACKEND_ROOT.parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))
if str(STUDIO_ROOT / "background_engine") not in sys.path:
    sys.path.insert(0, str(STUDIO_ROOT / "background_engine"))

from app.integrations.production_contracts import ProductionContext
from app.integrations.legacy.video_worker import entry_for, cache_identity
from app.integrations.faceswap_service import FaceSwapService


class FissionRoundTests(unittest.TestCase):
    def test_production_context_preserves_fission_round(self):
        ctx = ProductionContext.model_validate({
            "task_id": "tsk-1",
            "project_id": "proj-1",
            "country": "墨西哥",
            "keyword": "test",
            "product_id": "prd-1",
            "context_id": "ctx-1",
            "product_images": ["/tmp/a.jpg"],
            "source_document": "doc",
            "source_row": 1,
            "video_id": "123",
            "source_video": "/tmp/v.mp4",
            "fission_round": 2,
        })
        self.assertEqual(ctx.model_dump()["fission_round"], 2)

    def test_video_worker_entry_and_cache_identity_differ_across_fission_rounds(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vid = root / "src.mp4"
            img = root / "ref.jpg"
            vid.write_bytes(b"video-bytes")
            img.write_bytes(b"img-bytes")
            base = {
                "task_id": "tsk-1", "project_id": "proj-1", "country": "墨西哥",
                "keyword": "kw", "product_id": "prd-1", "context_id": "ctx-1",
                "video_id": "7710", "source_video": str(vid), "product_images": [str(img)],
                "source_document": "doc", "source_row": 1,
            }
            e1 = entry_for(base)
            e2 = entry_for({**base, "fission_round": 2})
            self.assertNotIn("fission_round", e1)
            self.assertEqual(e2["fission_round"], 2)
            self.assertNotEqual(cache_identity(e1, {}), cache_identity(e2, {}))

    def test_prompts_vision_payload_adds_variation_for_round_2(self):
        import prompts as bg_prompts
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ref = root / "ref.jpg"
            sheet = root / "sheet.jpg"
            ref.write_bytes(b"\xff\xd8\xff\xd9")
            sheet.write_bytes(b"\xff\xd8\xff\xd9")
            options = {
                "scene_guidance": "", "negative_guidance": "", "sample_frames": 9,
                "sample_width": 384, "temperature": 0.4, "prompt_max_chars": 5000,
                "negative_prompt_max_chars": 500, "negative_model_chars": 300,
            }
            p1 = bg_prompts._vision_payload({"country": "墨西哥", "keyword": "kw"}, [ref], sheet, "m", options)
            p2 = bg_prompts._vision_payload({"country": "墨西哥", "keyword": "kw", "fission_round": 2}, [ref], sheet, "m", options)
            self.assertEqual(p1["temperature"], 0.4)
            self.assertGreaterEqual(p2["temperature"], 0.75)
            self.assertIn("fission round #2", p2["messages"][1]["content"][0]["text"])
            self.assertNotIn("fission round", p1["messages"][1]["content"][0]["text"])

    def test_faceswap_excludes_embeddings_from_previous_generations(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            emb1 = root / "emb1.npy"
            emb1.write_bytes(b"emb1")

            class Repo:
                def __init__(self, data):
                    self._data = data
                def state(self):
                    return self._data

            task = {
                "id": "tsk-1",
                "country": "墨西哥",
                "context": {"production": {"compose_generation": 2}},
            }
            person = {"id": "ast-person-1"}
            state = {
                "tasks": [task],
                "assets": [{
                    "id": "ast-comp-1",
                    "task_id": "tsk-1",
                    "type": "compose",
                    "legacy_reference": {
                        "person_asset_id": "ast-person-1",
                        "compose_generation": 1,
                        "target_embedding_path": str(emb1),
                    },
                }],
            }
            svc = FaceSwapService.__new__(FaceSwapService)
            svc.repository = Repo(state)
            svc._selection_for_task_asset = lambda st, t, p: {"mode": "auto_new", "face_ids": [], "version": "auto:2"}
            plan = svc.resolve_compose_face_plan(task, person, {"ordinal": 1}, state=state)
            self.assertEqual(plan["mode"], "auto_new")
            self.assertIn(str(emb1), plan["exclude_embedding_paths"])

    def test_start_fission_from_completed_asset_creates_round_2_serial_queue_and_isolates_prompts(self):
        from app.integrations.production_service import ProductionService
        from app.config import Settings

        class MemoryRepo:
            def __init__(self, data):
                self.data = data
            def state(self):
                return self.data
            def mutate(self, fn):
                return fn(self.data)

        task = {
            "id": "tsk-1",
            "project_id": "proj-1",
            "status": "COMPLETED",
            "current_stage": "final",
            "execution_mode": "integration",
            "collector_result": {"source_asset_metadata": {"sha256": "a" * 64}},
            "context": {
                "task_context": {"context_id": "ctx-1", "video_id": "7710"},
                "production": {
                    "current_person_asset_id": "ast-person-1",
                    "compose_generation": 1,
                    "batch_id": "batch-1",
                    "manual_person_review": {"review_id": "rev-1", "person_asset_id": "ast-person-1"},
                    "person_serial_queues": [],
                    "automatic_external_requests": [],
                },
                "person_serial_queues": [{
                    "id": "person_serial-old",
                    "status": "COMPLETED",
                    "cursor": 1,
                    "items": [{
                        "task_id": "tsk-1",
                        "person_asset_id": "ast-person-1",
                        "manual_review_id": "rev-1",
                    }],
                }],
            },
        }
        state = {
            "tasks": [task],
            "assets": [
                {
                    "id": "ast-src-1", "task_id": "tsk-1", "type": "source",
                    "registry_status": "registered", "status": "downloaded",
                    "sha256": "a" * 64, "legacy_reference": {},
                },
                {
                    "id": "ast-person-1", "task_id": "tsk-1", "type": "person",
                    "registry_status": "registered", "status": "approved",
                    "source_system": "VideoFusionStudio", "sha256": "b" * 64,
                    "legacy_reference": {
                        "source_asset_id": "ast-src-1",
                        "source_sha256": "a" * 64,
                        "alpha_sha256": "c" * 64,
                    },
                },
            ],
            "reviews": [{
                "id": "rev-1", "task_id": "tsk-1", "asset_id": "ast-person-1", "status": "approved",
            }],
            "prompts": [{
                "id": "prm-r1-01", "task_id": "tsk-1", "ordinal": 1, "status": "READY",
            }],
            "runs": [],
            "batches": [],
            "audits": [],
            "quality_assessments": [],
        }

        svc = ProductionService.__new__(ProductionService)
        svc.repository = MemoryRepo(state)
        svc.settings = Settings()
        svc.start_lock = asyncio.Lock()
        svc.faceswap = None
        woken = []
        svc._history_guard = lambda **kw: None
        svc.business_asset = lambda asset: True
        svc._alpha_available = lambda person: True
        svc._person_review_approved = lambda tid, p: True
        svc._resolved_person_quality = lambda tid, p: {"status": "PASS"}
        svc._videofusion_person_quality_accepted = lambda tid, p, q: True
        svc._automatic_videofusion_receipt_valid = lambda *a, **kw: False
        svc._schedule_person_serial_resume = lambda qid: woken.append(qid)
        svc._media_implementation = lambda kind: {"impl": "v1"}

        self.assertEqual(len(svc._prompts_for_context(task)), 1)
        fp_r1 = svc._fingerprint(task, "background", "prm-x", state=state)

        res = asyncio.run(svc.start_fission_from_asset("ast-src-1"))
        self.assertTrue(res["accepted"])
        self.assertEqual(res["fission_round"], 2)
        self.assertEqual(res["compose_generation"], 2)
        self.assertEqual(task["status"], "COLLECTED")
        self.assertEqual(task["current_stage"], "prompt")
        self.assertEqual(len(woken), 1)
        self.assertEqual(woken[0], res["person_serial_queue_id"])
        # Round 2 sees 0 existing prompts so it generates 20 fresh prompts
        self.assertEqual(len(svc._prompts_for_context(task)), 0)
        # Fingerprint for round 2 differs from round 1
        fp_r2 = svc._fingerprint(task, "background", "prm-x", state=state)
        self.assertNotEqual(fp_r1, fp_r2)
        # Registering a round-2 prompt isolates it to round 2 without adding non-ORM columns to Prompt
        svc._register_prompt(task, {"id": "BG01", "prompt": "new", "negative_prompt": "neg", "cache_identity": "c2"}, "run-2")
        r2_prompts = svc._prompts_for_context(task)
        self.assertEqual(len(r2_prompts), 1)
        self.assertNotIn("fission_round", r2_prompts[0])
        self.assertIn(r2_prompts[0]["id"], task["context"]["production"]["fission_prompt_ids"]["2"])
        # Validate against strict Pydantic PromptView schema (extra="forbid")!
        from app.schemas import PromptView
        PromptView.model_validate(r2_prompts[0])

    def test_retry_failed_compose_preserves_compose_generation(self):
        from app.config import Settings
        from app.integrations.production_service import ProductionService, stage_requirements

        class MemoryRepo:
            def __init__(self, state):
                self._state = state
            def state(self):
                return self._state
            def mutate(self, fn):
                return fn(self._state)

        class FakeReadiness:
            async def check(self, refresh=True, stage=None, task_id=None):
                names = stage_requirements(stage, videofusion=True, jianying=True)
                return {"ready": True, "checks": [{"name": n, "status": "READY"} for n in names]}

        task = {
            "id": "tsk-retry-1",
            "execution_mode": "integration",
            "status": "FAILED",
            "current_stage": "compose",
            "context": {
                "production": {
                    "fission_round": 2,
                    "compose_generation": 2,
                    "current_person_asset_id": "ast-p-1",
                }
            },
        }
        state = {
            "tasks": [task],
            "assets": [
                {"id": "ast-s-1", "task_id": "tsk-retry-1", "type": "source", "registry_status": "registered", "sha256": "s1"},
                {"id": "ast-p-1", "task_id": "tsk-retry-1", "type": "person", "registry_status": "registered", "sha256": "p1"},
            ],
            "prompts": [],
            "runs": [],
            "batches": [],
            "stages": [],
            "audits": [],
            "reviews": [],
            "quality_assessments": [],
        }
        svc = ProductionService.__new__(ProductionService)
        svc.repository = MemoryRepo(state)
        svc.settings = Settings()
        svc.start_lock = asyncio.Lock()
        svc.readiness = FakeReadiness()
        svc.videofusion_composition = True
        svc.jianying_cutout_only = True
        svc._history_guard = lambda **kw: None
        svc._serial_guard = lambda *a, **kw: None
        svc._serial_active = lambda st: None
        svc.policy = lambda: {"auto_advance": True}
        svc._validate_start = lambda st, tids, retry, stage, pid, paid: None

        # 1) Mid-round FAILED resume at stage="compose" must keep compose_generation=2 (no re-compose of BG01..BG13)
        res = asyncio.run(svc.start(["tsk-retry-1"], retry=True, stage="compose"))
        self.assertTrue(res["accepted"])
        self.assertEqual(task["context"]["production"]["compose_generation"], 2)

        # 2) Rejected review retry at stage="compose" MUST bump compose_generation 2 -> 3
        state["batches"].clear()
        task["status"] = "FAILED"
        task["context"]["production"]["rejected_review"] = {"review_id": "rev-1"}
        res2 = asyncio.run(svc.start(["tsk-retry-1"], retry=True, stage="compose"))
        self.assertTrue(res2["accepted"])
        self.assertEqual(task["context"]["production"]["compose_generation"], 3)
        self.assertNotIn("rejected_review", task["context"]["production"])

        # 3) Explicit retry of an already COMPLETED task at stage="compose" MUST bump 3 -> 4
        state["batches"].clear()
        task["status"] = "COMPLETED"
        res3 = asyncio.run(svc.start(["tsk-retry-1"], retry=True, stage="compose"))
        self.assertTrue(res3["accepted"])
        self.assertEqual(task["context"]["production"]["compose_generation"], 4)


if __name__ == "__main__":
    unittest.main()
