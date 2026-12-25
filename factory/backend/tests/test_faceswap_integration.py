import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException

from app.integrations.collector_service import CollectorService
from app.integrations.faceswap_service import FaceSwapService, FaceSwapSettings
from app.integrations.legacy import videofusion_compose_worker as compose_worker
from app.integrations.production_service import ProductionService
from tests import test_videofusion_source_queue as _queue_tests

Repository = _queue_tests.Repository


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FaceSwapServiceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.storage = self.root / "storage"
        self.storage.mkdir()
        self.repository = Repository()
        self.source_path = self.storage / "source.mp4"
        self.source_path.write_bytes(b"source-video")
        self.person_path = self.storage / "person.mkv"
        self.person_path.write_bytes(b"person-rgb")
        self.repository.data["tasks"].append({
            "id": "tsk-1",
            "country": "US",
            "execution_mode": "integration",
            "status": "COMPLETED",
            "context": {"production": {"current_person_asset_id": "ast-person-1"}},
        })
        self.repository.data["assets"].extend([
            {
                "id": "ast-source-1",
                "task_id": "tsk-1",
                "type": "source",
                "registry_status": "registered",
                "storage_path": str(self.source_path),
                "sha256": sha(b"source-video"),
            },
            {
                "id": "ast-person-1",
                "task_id": "tsk-1",
                "type": "person",
                "registry_status": "registered",
                "storage_path": str(self.person_path),
                "sha256": sha(b"person-rgb"),
                "legacy_reference": {"source_asset_id": "ast-source-1", "source_sha256": sha(b"source-video")},
            },
        ])
        self.service = FaceSwapService(
            self.repository,
            SimpleNamespace(storage_root=self.storage),
            project_root=self.root / "engine",
        )

    def _seed_library_face(self, face_id: str, *, name="Host", country="US", gender="female", age_group="20s", enabled=True):
        entry_dir = self.service.library_root / face_id
        entry_dir.mkdir(parents=True, exist_ok=True)
        face_file = entry_dir / "face.png"
        emb_file = entry_dir / "embedding.npy"
        face_file.write_bytes(f"png-{face_id}".encode())
        emb_file.write_bytes(f"emb-{face_id}".encode())
        record = {
            "face_id": face_id,
            "name": name,
            "country": country,
            "gender": gender,
            "age_group": age_group,
            "source": "manual_upload",
            "enabled": enabled,
            "tags": ["clear"],
            "face_path": str(face_file),
            "face_sha256": sha(face_file.read_bytes()),
            "embedding_path": str(emb_file),
            "embedding_sha256": sha(emb_file.read_bytes()),
            "use_count": 0,
            "created_at": "2026-12-01T00:00:00Z",
        }
        self.service._mutate_library(lambda faces: faces.append(record))
        return record

    def test_settings_defaults_and_validation(self):
        defaults = self.service.load_settings()
        self.assertTrue(defaults["enabled"])
        self.assertFalse(defaults["enhancer_enabled"])
        self.assertEqual(defaults["swap_passes"], 2)
        self.assertEqual(defaults["frame_stride_60fps"], 2)
        self.assertAlmostEqual(defaults["color_match_strength"], 0.65)
        self.assertAlmostEqual(defaults["max_host_similarity"], 0.35)

        saved = self.service.save_settings({
            "enabled": False,
            "multi_host_mode": "swap_top_two",
            "enhancer_blend": 0.4,
            "frame_stride_60fps": 1,
            "color_match_strength": 0.5,
            "max_host_similarity": 0.3,
        })
        self.assertFalse(saved["enabled"])
        self.assertFalse(self.service.is_enabled())
        with self.assertRaises(HTTPException):
            self.service.save_settings({"yaw_fade_start_deg": 70, "yaw_fade_end_deg": 60})
        with self.assertRaises(Exception):
            FaceSwapSettings.model_validate({"multi_host_mode": "everyone"})
        with self.assertRaises(Exception):
            FaceSwapSettings.model_validate({"frame_stride_60fps": 3})
        with self.assertRaises(Exception):
            FaceSwapSettings.model_validate({"swap_passes": 3})

    def test_status_reports_missing_environment(self):
        status = self.service.status()
        self.assertFalse(status["ready"])
        self.assertIn("hyperswap_1a_256", status["missing_models"])

    def test_face_library_upload_generate_filter_toggle_and_delete(self):
        def fake_cli(argv):
            mode = argv[argv.index("--mode") + 1]
            out_path = Path(argv[argv.index("--output") + 1])
            if mode == "ingest":
                out_dir = Path(argv[argv.index("--output-dir") + 1])
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / "face.png").write_bytes(b"normalized-face")
                (out_dir / "embedding.npy").write_bytes(b"embedding-bytes")
                out_path.write_text(json.dumps({
                    "status": "READY",
                    "gender": "female",
                    "age_bucket": "20s",
                    "age_group": "20s",
                    "face_path": str(out_dir / "face.png"),
                    "face_sha256": sha(b"normalized-face"),
                    "embedding_path": str(out_dir / "embedding.npy"),
                    "embedding_sha256": sha(b"embedding-bytes"),
                }))
            else:
                out_dir = self.service.library_root / "face-gen0000000000001"
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / "face.png").write_bytes(b"gen-face")
                (out_dir / "embedding.npy").write_bytes(b"gen-emb")
                out_path.write_text(json.dumps({
                    "status": "READY",
                    "created": [{
                        "face_id": "face-gen0000000000001",
                        "country": "DE",
                        "gender": "male",
                        "age_group": "30s",
                        "seed": 123,
                        "prompt": "portrait",
                        "face_path": str(out_dir / "face.png"),
                        "face_sha256": sha(b"gen-face"),
                        "embedding_path": str(out_dir / "embedding.npy"),
                        "embedding_sha256": sha(b"gen-emb"),
                    }],
                }))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with patch.object(self.service, "_run_library_cli", side_effect=fake_cli), \
             patch.object(self.service, "is_ready", return_value=True):
            uploaded = self.service.upload_face(b"raw-png-bytes", "host.png", name="US-Host", country="US", tags=["studio"])
            generated = self.service.generate_library_faces({"country": "DE", "gender": "male", "age_group": "30s", "count": 1})

        self.assertEqual(uploaded["source"], "upload")
        self.assertEqual(generated["count"], 1)
        self.assertEqual(self.service.list_library()["total"], 2)
        self.assertEqual(self.service.list_library(country="DE", gender="male")["total"], 1)
        self.assertEqual(self.service.list_library(q="studio")["total"], 1)

        # Bind uploaded face to person asset, then toggle/delete and confirm selection scrubs cleanly
        saved_sel = self.service.save_face_selection("ast-person-1", [uploaded["face_id"]])
        self.assertEqual(saved_sel["mode"], "library")
        self.service.update_face(uploaded["face_id"], {"enabled": False})
        with self.assertRaises(HTTPException):
            self.service.save_face_selection("ast-person-1", [uploaded["face_id"]])
        # Disabled faces must not stay active in selection
        self.assertEqual(self.service.get_face_selection("ast-person-1")["mode"], "auto_new")

        self.service.update_face(uploaded["face_id"], {"enabled": True})
        self.service.save_face_selection("ast-person-1", [uploaded["face_id"]])
        self.service.delete_face(uploaded["face_id"])
        self.assertEqual(self.service.get_face_selection("ast-person-1")["mode"], "auto_new")
        self.assertEqual(self.service.list_library()["total"], 1)

    def test_selection_library_vs_auto_new_never_reuses_library(self):
        self._seed_library_face("face-aaaa1111bbbb2222", name="Lib-A")
        self._seed_library_face("face-cccc3333dddd4444", name="Lib-B")

        task = self.repository.data["tasks"][0]
        source = self.repository.data["assets"][0]
        person = self.repository.data["assets"][1]

        # Even with 2 enabled library faces, unselected default MUST always use auto_new
        for asset in (source, person):
            self.assertEqual(self.service.get_face_selection(asset["id"])["mode"], "auto_new")
        plan_1 = self.service.resolve_compose_face_plan(task, person, {"id": "p1", "ordinal": 1})
        plan_2 = self.service.resolve_compose_face_plan(task, person, {"id": "p2", "ordinal": 2})
        self.assertEqual(plan_1["mode"], "auto_new")
        self.assertEqual(plan_2["mode"], "auto_new")
        self.assertNotIn("face_id", plan_1)
        self.assertNotEqual(plan_1["seed"], plan_2["seed"])

        # Saving library selection on source propagates to linked person too
        tok_before = self.service.compose_fingerprint_token(task, person, {"id": "p1", "ordinal": 1})
        self.service.save_face_selection("ast-source-1", ["face-aaaa1111bbbb2222", "face-cccc3333dddd4444"])
        task = self.repository.data["tasks"][0]
        self.assertEqual(
            self.service.resolve_compose_face_plan(task, person, {"id": "p1", "ordinal": 1})["face_id"],
            "face-aaaa1111bbbb2222",
        )
        self.assertEqual(
            self.service.resolve_compose_face_plan(task, person, {"id": "p2", "ordinal": 2})["face_id"],
            "face-cccc3333dddd4444",
        )
        self.assertEqual(
            self.service.resolve_compose_face_plan(task, person, {"id": "p3", "ordinal": 3})["face_id"],
            "face-aaaa1111bbbb2222",
        )
        tok_after = self.service.compose_fingerprint_token(task, person, {"id": "p1", "ordinal": 1})
        self.assertNotEqual(tok_before, tok_after)

        # Updating swap_passes or clearing selection also invalidates compose fingerprint
        self.service.save_settings({"swap_passes": 1})
        tok_passes = self.service.compose_fingerprint_token(task, person, {"id": "p1", "ordinal": 1})
        self.assertNotEqual(tok_after, tok_passes)

        summary = self.service.task_summary("tsk-1")
        self.assertEqual(summary["selection"]["mode"], "library")

        self.service.save_face_selection("ast-person-1", [])
        self.assertEqual(self.service.get_face_selection("ast-person-1")["mode"], "auto_new")


class SourceQueueDirectDispatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.base = _queue_tests.VideoFusionSourceQueueTests("setUp")
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        self.intake, self.repository = self.base.intake, self.base.repository

    async def test_source_queue_dispatches_original_without_matting_source_fields(self):
        _, asset_id, _ = self.base.tasks[0]
        self.base._attach_transport()
        await self.intake.start_from_asset(asset_id)
        await self.intake._advance()
        self.assertEqual(len(self.base.posts), 1)
        manifest = json.loads(self.intake.manifest.read_bytes())["entries"][0]
        original = next(a for a in self.repository.data["assets"] if a["id"] == asset_id)
        self.assertEqual(manifest["source_sha256"], original["sha256"])
        self.assertEqual(Path(manifest["source_video"]).resolve(), Path(original["storage_path"]).resolve())
        for obsolete in ("matting_source_video", "matting_source_sha256", "faceswap_receipt_sha256"):
            self.assertNotIn(obsolete, manifest)

    async def test_completed_or_ambiguous_earlier_entry_never_blocks_later_queued_task(self):
        t_old, a_old, _ = self.base.tasks[0]
        t_new, a_new, _ = self.base.tasks[1]
        self.base._attach_transport()
        await self.intake.start_from_asset(a_old)
        await self.intake.start_from_asset(a_new)
        # Simulate an old DISPATCHED entry belonging to a COMPLETED task whose cutout media ID changed
        old_entry = self.intake.get(t_old)
        old_task = next(t for t in self.repository.data["tasks"] if t["id"] == t_old)
        old_task["status"] = "COMPLETED"
        old_entry["status"] = "DISPATCHED"
        old_entry["native_queue_entry_id"] = "a" * 32

        staged = self.intake._stage()
        self.assertEqual([e["task_id"] for e, _ in staged], [t_new])

        # Also simulate an earlier non-completed entry with VIDEOFUSION_QUEUE_IDENTITY_AMBIGUOUS
        old_task["status"] = "COLLECTED"
        self.base.native_queue.append({
            "id": "a" * 32,
            "media_id": "deadbeef" * 4,
            "handoff_id": old_entry["handoff_id"],
            "job_id": "b" * 32,
            "status": "handoff_failed",
            "options": {"mode": "jianying-fine"},
        })
        await self.intake._advance()
        new_entry = self.intake.get(t_new)
        self.assertEqual(new_entry["status"], "DISPATCHED")
        self.assertEqual(len(self.base.posts), 1)


class ComposeWorkerSchemeATests(unittest.TestCase):
    def _import_evidence_fixture(self, storage: Path, recipe_schema: str):
        directory = storage / "person"
        directory.mkdir()
        fps, frames = 30.0, 3
        timestamps = [i / fps for i in range(frames)]
        recipe = directory / "import_recipe.json"
        recipe.write_text(json.dumps({"schema": recipe_schema, "videofusion_exported_tracks_reused": True}))
        hashes = directory / "frame_hashes.json"
        hashes.write_text(json.dumps({"algorithm": "sha256", "rgb_pixel_format": "rgb48le", "alpha_pixel_format": "gray16le",
                                      "rgb": ["a" * 64] * frames, "alpha": ["b" * 64] * frames}))
        mapping = directory / "time_mapping.json"
        mapping.write_text(json.dumps({"source_sha256": "r" * 64, "normalized_frame_timestamps_s": timestamps,
                                       "alpha_frame_timestamps_s": timestamps, "original_frame_timestamps_s": timestamps}))
        manifest_path = directory / "videofusion_manifest.json"
        media = {"frame_count": frames, "width": 8, "height": 8, "fps": fps, "codec": "ffv1", "pix_fmt": "gbrp16le",
                 "audio": []}
        alpha_media = {**media, "pix_fmt": "gray16le", "audio": []}
        manifest = {
            "schema": "factory.foreground.v1", "status": "READY", "workflow_source": "videofusion_studio",
            "task_id": "tsk-x", "context_id": "ctx-x", "alpha_mode": "straight",
            "presentation_timestamps_verified": True,
            "videofusion_handoff": {"input_rgb_sha256": "r" * 64, "input_alpha_sha256": "s" * 64},
            "workflow_path": str(recipe), "workflow_sha256": sha(recipe.read_bytes()),
            "frame_hashes_sha256": sha(hashes.read_bytes()), "time_mapping_sha256": sha(mapping.read_bytes()),
            "media": media, "rgb_media": media, "alpha_media": alpha_media,
        }
        person = {"source_system": "VideoFusionStudio", "sha256": "r" * 64}
        reference = {"full_decode_verified": True, "alpha_sha256": "s" * 64,
                     "workflow_sha256": manifest["workflow_sha256"],
                     "frame_hashes_sha256": manifest["frame_hashes_sha256"],
                     "time_mapping_sha256": manifest["time_mapping_sha256"],
                     "frame_hashes_path": str(hashes), "time_mapping_path": str(mapping)}
        context = {"task_id": "tsk-x", "context_id": "ctx-x"}
        return context, person, reference, manifest, manifest_path, media

    def test_verified_import_evidence_accepts_jianying_export_import_recipe(self):
        for schema, expected in (("factory.jianying-export-import.v1", True), ("factory.manual-import.v1", True),
                                 ("factory.unknown.v1", False)):
            with self.subTest(schema=schema), tempfile.TemporaryDirectory() as tmp:
                storage = Path(tmp).resolve()
                context, person, reference, manifest, manifest_path, media = self._import_evidence_fixture(storage, schema)
                self.assertIs(compose_worker.verified_import_evidence(
                    context, person, reference, manifest, manifest_path, media, storage), expected)

    def test_verified_import_evidence_still_rejects_tampered_hashes(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = Path(tmp).resolve()
            context, person, reference, manifest, manifest_path, media = self._import_evidence_fixture(
                storage, "factory.jianying-export-import.v1")
            Path(reference["frame_hashes_path"]).write_text(json.dumps({"algorithm": "sha256"}))
            self.assertFalse(compose_worker.verified_import_evidence(
                context, person, reference, manifest, manifest_path, media, storage))

    def test_production_context_preserves_faceswap_payload(self):
        from app.integrations.production_contracts import ProductionContext
        sample = {
            "task_id": "tsk-1", "project_id": "proj-1", "country": "US",
            "keyword": "kw", "product_id": "p1", "context_id": "ctx-1",
            "product_images": ["/tmp/img.png"], "source_document": "doc",
            "source_row": 0, "video_id": "v1", "source_video": "/tmp/src.mp4",
            "faceswap": {"enabled": True, "generation": 1, "face_plan": {"mode": "auto_new", "seed": 7}},
        }
        dumped = ProductionContext.model_validate(sample).model_dump()
        self.assertEqual(dumped["faceswap"], sample["faceswap"])

    def test_faceswap_identity_part_changes_with_face_plan_and_settings(self):
        self.assertEqual(compose_worker._faceswap_identity_part(None), {"enabled": False})
        self.assertEqual(compose_worker._faceswap_identity_part({"enabled": False}), {"enabled": False})
        cfg_a = {"enabled": True, "generation": 1, "face_plan": {"mode": "auto_new", "seed": 10}, "settings": {"swap_passes": 2}}
        cfg_b = {"enabled": True, "generation": 1, "face_plan": {"mode": "library", "face_id": "f1", "face_sha256": "x"}, "settings": {"swap_passes": 2}}
        cfg_c = {"enabled": True, "generation": 2, "face_plan": {"mode": "library", "face_id": "f1", "face_sha256": "x"}, "settings": {"swap_passes": 2}}
        self.assertNotEqual(compose_worker._faceswap_identity_part(cfg_a), compose_worker._faceswap_identity_part(cfg_b))
        self.assertNotEqual(compose_worker._faceswap_identity_part(cfg_b), compose_worker._faceswap_identity_part(cfg_c))

    def test_compose_invokes_scheme_a_and_records_faceswap_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = Path(tmp).resolve()
            rgb = storage / "rgb.mkv"
            alpha = storage / "alpha.mkv"
            bg = storage / "bg.png"
            orig = storage / "orig.mp4"
            mother = storage / "mother.json"
            rgb.write_bytes(b"rgb")
            alpha.write_bytes(b"alpha")
            bg.write_bytes(b"bg")
            orig.write_bytes(b"orig")
            mother.write_text(json.dumps({"bound_source_path": str(orig)}))

            person = {
                "id": "ast-p",
                "storage_path": str(rgb),
                "sha256": sha(b"rgb"),
                "legacy_reference": {
                    "alpha_path": str(alpha),
                    "alpha_sha256": sha(b"alpha"),
                    "manifest_path": str(mother),
                    "manifest_sha256": sha(mother.read_bytes()),
                    "source_sha256": sha(b"orig"),
                    "alpha_mode": "straight",
                    "version": 1,
                },
            }
            background = {"id": "ast-b", "storage_path": str(bg), "sha256": sha(b"bg")}
            context = {
                "task_id": "tsk-1",
                "context_id": "ctx-1",
                "run_id": "run-1",
                "source_video": str(orig),
                "person_asset": person,
                "background_asset": background,
                "job": {"id": "BG01", "ordinal": 1},
                "faceswap": {
                    "enabled": True,
                    "generation": 1,
                    "settings": {"swap_passes": 2},
                    "face_plan": {"mode": "auto_new", "seed": 42, "selection_version": "auto:1"},
                },
            }

            def fake_render(*args, output, root, **kwargs):
                Path(output).write_bytes(b"composed-mp4")
                return {
                    "engine": "faceswap.stream_compose.v1",
                    "faceswap_receipt": {
                        "schema": "faceswap.stream_compose.v1",
                        "face_source": "auto_new",
                        "face_id": None,
                        "face_name": None,
                        "target_face_path": str(root / "target_face.png"),
                        "target_face_sha256": "a" * 64,
                        "target_embedding_path": str(root / "target_embedding.npy"),
                        "swap_coverage_ratio": 0.95,
                        "analysis_cache_key": "cache-1",
                    },
                }

            media_stub = {"width": 1080, "height": 1920, "codec": "h264", "fps": 60.0, "fps_rational": "60/1", "frame_count": 60, "audio": []}
            with patch.object(compose_worker, "probe", return_value=media_stub), \
                 patch.object(compose_worker, "paired_verify"), \
                 patch.object(compose_worker, "decode_verify"), \
                 patch.object(compose_worker, "verify_composition_timeline", return_value={"ok": True}), \
                 patch.object(compose_worker, "implementation_fingerprint", return_value={"engine": "test"}), \
                 patch.object(compose_worker, "composition_mother_identity", return_value={}), \
                 patch.object(compose_worker, "_render_with_faceswap", side_effect=fake_render) as render_mock:
                manifest, root_dir, cached = compose_worker.compose(context, storage / "out", storage, {"output_short_side": 1080, "output_crf": 18})

            self.assertFalse(cached)
            render_mock.assert_called_once()
            self.assertEqual(manifest["faceswap"]["face_source"], "auto_new")
            self.assertTrue((root_dir / "Composite.mp4").is_file())


class PersonRecomposeBypassCutoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_from_person_on_completed_task_enters_compose_and_skips_cutout(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = Path(tmp).resolve()
            src = storage / "src.mp4"
            rgb = storage / "rgb.mkv"
            alpha = storage / "alpha.mkv"
            bg = storage / "bg1.png"
            for f, data in ((src, b"src"), (rgb, b"rgb"), (alpha, b"alpha"), (bg, b"bg")):
                f.write_bytes(data)

            repo = Repository()
            repo.data["tasks"].append({
                "id": "tsk-1",
                "execution_mode": "integration",
                "status": "COMPLETED",
                "current_stage": "final",
                "country": "US",
                "collector_result": {"video_id": "v1"},
                "context": {
                    "production": {
                        "current_person_asset_id": "ast-p",
                        "compose_generation": 1,
                    },
                },
            })
            repo.data["prompts"] = [
                {"id": f"pr-{i}", "task_id": "tsk-1", "ordinal": i, "status": "READY", "prompt": "p", "negative_prompt": "n", "scene_type": "s"}
                for i in range(1, 21)
            ]
            repo.data["assets"] = [
                {"id": "ast-s", "task_id": "tsk-1", "type": "source", "registry_status": "registered", "status": "ready", "storage_path": str(src), "sha256": sha(b"src"), "legacy_reference": {}},
                {"id": "ast-p", "task_id": "tsk-1", "type": "person", "registry_status": "registered", "status": "approved", "storage_path": str(rgb), "sha256": sha(b"rgb"), "legacy_reference": {"alpha_path": str(alpha), "alpha_sha256": sha(b"alpha"), "source_asset_id": "ast-s", "source_sha256": sha(b"src")}},
                {"id": "ast-b1", "task_id": "tsk-1", "type": "background", "registry_status": "registered", "status": "ready", "storage_path": str(bg), "sha256": sha(b"bg"), "legacy_reference": {"prompt_id": "pr-1"}},
            ]

            faceswap = FaceSwapService(repo, SimpleNamespace(storage_root=storage), project_root=storage / "engine")
            entry_dir = faceswap.library_root / "face-1111222233334444"
            entry_dir.mkdir(parents=True)
            (entry_dir / "face.png").write_bytes(b"f")
            (entry_dir / "embedding.npy").write_bytes(b"e")
            faceswap._mutate_library(lambda rows: rows.append({
                "face_id": "face-1111222233334444", "name": "TestFace", "enabled": True,
                "face_path": str(entry_dir / "face.png"), "face_sha256": sha(b"f"),
                "embedding_path": str(entry_dir / "embedding.npy"), "embedding_sha256": sha(b"e"),
            }))
            faceswap.save_face_selection("ast-p", ["face-1111222233334444"])

            svc = ProductionService.__new__(ProductionService)
            svc.repository = repo
            svc.settings = SimpleNamespace(storage_root=storage, legacy_video_auto_root=storage)
            svc.registry = MagicMock()
            svc.registry.content.return_value = (rgb, sha(b"rgb"))
            svc.start_lock = __import__("asyncio").Lock()
            svc.faceswap = faceswap
            svc._history_guard = lambda **kw: None
            svc._alpha_available = lambda asset: True
            svc._person_review_approved = lambda tid, p: True
            svc.business_asset = lambda asset: True
            svc._media_implementation = lambda stage: {"provider": "videofusion_studio"}
            svc.start = AsyncMock(return_value={"accepted": True, "batch_id": "b-recompose", "status": "queued"})
            svc.launch = AsyncMock(return_value=None)
            repo.data["assets"][2]["legacy_reference"]["factory_fingerprint"] = svc._fingerprint(
                repo.data["tasks"][0], "background", "pr-1"
            )

            with patch("app.integrations.production_service.probe_media", return_value={"duration": 10.0, "width": 1080, "height": 1920, "fps": 60.0}):
                res = await svc.start_from_person_asset("ast-p")

            self.assertEqual(res["stage"], "compose")
            self.assertFalse(res["reused"])
            svc.start.assert_awaited_once_with(
                ["tsk-1"], retry=True, stage="compose", prompt_id=None, person_asset_id="ast-p",
                serial_queue_id=None, _serial_authorization_retry=None,
            )


class CollectorAutoHandoffTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        storage = Path(directory.name)
        self.repository = Repository()
        self.repository.data["tasks"].append({"id": "t1", "status": "COLLECTED", "context": {}})
        self.repository.data["assets"].append({"id": "a1", "task_id": "t1", "type": "source", "registry_status": "registered"})
        self.service = CollectorService.__new__(CollectorService)
        self.service.repository = self.repository
        self.service.settings = SimpleNamespace(storage_root=storage, collector_unattended_enabled=True)
        self.service.auto_handoff = AsyncMock(return_value={"status": "QUEUED", "message": "ok"})

    async def test_collected_source_is_handed_to_cutout_without_review(self):
        await self.service._auto_handoff_source("t1")
        self.service.auto_handoff.assert_awaited_once_with("a1")

    async def test_not_collected_duplicate_or_disabled_policy_do_nothing(self):
        self.repository.data["tasks"][0]["status"] = "QUARANTINED"
        await self.service._auto_handoff_source("t1")
        self.repository.data["tasks"][0].update(status="COLLECTED", context={"collection_identity": {"status": "DUPLICATE_SKIPPED"}})
        await self.service._auto_handoff_source("t1")
        self.repository.data["tasks"][0]["context"] = {}
        self.service.settings.collector_unattended_enabled = False
        await self.service._auto_handoff_source("t1")
        self.service.auto_handoff.assert_not_awaited()

    async def test_handoff_failure_never_breaks_the_collector_run(self):
        self.service.auto_handoff = AsyncMock(side_effect=RuntimeError("boom"))
        await self.service._auto_handoff_source("t1")
        self.assertTrue(any(a.get("action") == "collector.auto_handoff" or "auto_handoff" in str(a)
                            for a in self.repository.data.get("audits", [])))


class TierBReconstructedCompositionTests(unittest.TestCase):
    def test_verify_reconstructed_composition_enforces_30fps_1080x1920_and_aac(self):
        from app.integrations.media_contract import verify_reconstructed_composition

        source = {"audio": [{"codec_name": "aac", "sample_rate": "44100", "channels": 2}]}
        good_out = {
            "width": 1080, "height": 1920, "codec": "h264", "frame_count": 1120,
            "fps": 30.0, "duration": 37.33,
            "audio": [{"codec_name": "aac", "sample_rate": "48000", "channels": 2}],
        }
        res = verify_reconstructed_composition("out.mp4", source, good_out, expected_size=(1080, 1920), expected_fps=30.0)
        self.assertTrue(res["reconstructed"])
        self.assertEqual(res["audio_codec"], "aac")

        bad_alac = {**good_out, "audio": [{"codec_name": "alac", "sample_rate": "44100", "channels": 2}]}
        with self.assertRaises(RuntimeError):
            verify_reconstructed_composition("out.mp4", source, bad_alac, expected_size=(1080, 1920), expected_fps=30.0)

        bad_size = {**good_out, "height": 1926}
        with self.assertRaises(RuntimeError):
            verify_reconstructed_composition("out.mp4", source, bad_size, expected_size=(1080, 1920), expected_fps=30.0)

    def test_completed_videos_accepts_reconstructed_different_frame_count(self):
        from app.integrations.completed_videos import verified_composition_manifest

        with tempfile.TemporaryDirectory() as tmp:
            storage = Path(tmp).resolve()
            mpath = storage / "manifest.json"
            manifest = {
                "schema": "factory.composition.v1",
                "status": "READY",
                "full_decode_verified": True,
                "execution_scope": "PRODUCTION",
                "cutout_inference_executions": 0,
                "task_id": "t1",
                "context_id": "ctx1",
                "person_asset_id": "p1",
                "background_asset_id": "b1",
                "rgb_sha256": "r" * 64,
                "alpha_sha256": "a" * 64,
                "source_sha256": "s" * 64,
                "background_sha256": "g" * 64,
                "output_sha256": "o" * 64,
                "source_media": {"frame_count": 2478},
                "output_media": {"frame_count": 1120},
                "timeline_reconstructed": True,
            }
            mpath.write_text(json.dumps(manifest), encoding="utf-8")
            task = {"id": "t1", "context": {"task_context": {"context_id": "ctx1"}}}
            source = {"id": "s1", "sha256": "s" * 64}
            person = {
                "id": "p1", "sha256": "r" * 64, "source_system": "Jianying",
                "probe_metadata": {"frame_count": 2478},
                "legacy_reference": {"alpha_sha256": "a" * 64, "source_sha256": "s" * 64},
            }
            background = {"id": "b1", "sha256": "g" * 64}
            composition = {"id": "c1", "sha256": "o" * 64, "legacy_reference": {"manifest_path": str(mpath)}}
            digest = verified_composition_manifest(storage, task, source, person, background, composition)
            self.assertEqual(len(digest), 64)

    def test_extract_job_ordinal_and_stat_guarded_digest(self):
        self.assertEqual(compose_worker._extract_job_ordinal({"id": "BG07"}), 7)
        self.assertEqual(compose_worker._extract_job_ordinal({"id": "BG20", "ordinal": None}), 20)
        self.assertEqual(compose_worker._extract_job_ordinal({"id": "BG02", "ordinal": 15}), 15)
        self.assertEqual(compose_worker._extract_job_ordinal(None), 1)

        with tempfile.TemporaryDirectory() as tmp:
            storage = Path(tmp).resolve()
            big = storage / "big.mkv"
            payload = b"x" * (4 * 1024 * 1024 + 128)
            big.write_bytes(payload)
            expected = sha(payload)
            self.assertEqual(compose_worker.verified_digest(big, storage), expected)
            self.assertTrue((storage / "faceswap_cache" / ".verified_digests.json").is_file())
            with patch.object(compose_worker, "digest", side_effect=AssertionError("should hit stat cache")):
                self.assertEqual(compose_worker.verified_digest(big, storage), expected)

    def test_transient_runtime_error_marks_compose_result_retryable(self):
        import sys
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            ctx_path = base / "ctx.json"
            res_path = base / "res.json"
            ctx_path.write_text(json.dumps({"task_id": "t1", "context_id": "c1"}), encoding="utf-8")
            with patch.object(compose_worker, "load_legacy", return_value={}), \
                 patch.object(compose_worker, "compose", side_effect=RuntimeError("FACESWAP_MFLUX_TIMEOUT")), \
                 patch.object(sys, "argv", ["w", "--legacy-root", str(base), "--stage", "compose",
                                            "--context", str(ctx_path), "--result", str(res_path),
                                            "--directory", str(base), "--factory-storage-root", str(base)]):
                rc = compose_worker.main()
            self.assertEqual(rc, 1)
            out = json.loads(res_path.read_text(encoding="utf-8"))
            self.assertEqual(out["status"], "FAILED")
            self.assertTrue(out["retryable"])

            with patch.object(compose_worker, "load_legacy", return_value={}), \
                 patch.object(compose_worker, "compose", side_effect=ValueError("videofusion_composition_input_identity_mismatch")), \
                 patch.object(sys, "argv", ["w", "--legacy-root", str(base), "--stage", "compose",
                                            "--context", str(ctx_path), "--result", str(res_path),
                                            "--directory", str(base), "--factory-storage-root", str(base)]):
                compose_worker.main()
            out_val = json.loads(res_path.read_text(encoding="utf-8"))
            self.assertFalse(out_val["retryable"])


class PlanBPipelinedExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def test_parallel_compose_waits_for_first_gate_then_overlaps_bg_and_dual_compose(self):
        import asyncio
        from tests import test_videofusion_completion as vf_tests

        case = vf_tests.VideoFusionCompletionTests("test_approval_to_twenty_without_new_review_then_archive")
        await case.asyncSetUp()
        try:
            fake_faceswap = MagicMock()
            fake_faceswap.is_enabled.return_value = True
            fake_faceswap.build_compose_payload.side_effect = lambda task, person, prompt, state=None: {
                "enabled": True, "generation": 1, "settings": {"swap_passes": 1},
                "face_plan": {"mode": "auto_new", "seed": 100 + int(prompt["ordinal"])},
            }
            case.service.faceswap = fake_faceswap

            active_composes = 0
            max_concurrent_composes = 0
            bg2_started_after_compose1_done = False
            compose1_done = False
            bg_during_compose = False
            orig_vs = case.service._video_stage

            async def timed_video_stage(batch_id, task_id, stage, context, prompt=None):
                nonlocal active_composes, max_concurrent_composes, compose1_done, bg2_started_after_compose1_done, bg_during_compose
                ordinal = prompt["ordinal"] if prompt else None
                if stage == "background":
                    if ordinal == 2:
                        bg2_started_after_compose1_done = compose1_done
                    if active_composes > 0:
                        bg_during_compose = True
                    await asyncio.sleep(0.004)
                    return await orig_vs(batch_id, task_id, stage, context, prompt)
                if stage == "compose":
                    active_composes += 1
                    max_concurrent_composes = max(max_concurrent_composes, active_composes)
                    try:
                        await asyncio.sleep(0.015)
                        res = await orig_vs(batch_id, task_id, stage, context, prompt)
                    finally:
                        active_composes -= 1
                    if ordinal == 1:
                        compose1_done = True
                    return res
                return await orig_vs(batch_id, task_id, stage, context, prompt)

            case.service._video_stage = timed_video_stage
            await case.pipeline()

            state = case.repository.state()
            task = state["tasks"][0]
            self.assertEqual(task["status"], "COMPLETED")
            self.assertTrue(bg2_started_after_compose1_done)
            self.assertTrue(bg_during_compose)
            self.assertEqual(max_concurrent_composes, 2)
            queue_completed = task["context"]["person_serial_queues"][0]["completed"][0]["assets"]
            self.assertEqual([row["ordinal"] for row in queue_completed], list(range(1, 21)))
        finally:
            await case.asyncTearDown()


if __name__ == "__main__":
    unittest.main()
