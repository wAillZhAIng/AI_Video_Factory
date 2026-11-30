import copy
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

from app.config import Settings
from app.domain import now
from app.integrations.asset_registry import AssetRegistry, file_hash, probe_media
from app.repository import StateRepository

SEED = Path(__file__).parents[1] / "app/seed.json"


def person_fixture(directory, task, *, rgb=None, alpha=None):
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    rgb, alpha = Path(rgb).resolve() if rgb else directory / "RGB.mkv", Path(alpha).resolve() if alpha else directory / "Alpha.mkv"
    for path, content in ((rgb, b"unit-rgb"), (alpha, b"unit-alpha"), (directory / "source.mp4", b"unit-source"),
                          (directory / "Preview_black.mp4", b"unit-preview")):
        if not path.exists():
            path.write_bytes(content)
    media = {"width": 64, "height": 96, "fps": 6, "duration": 2, "codec": "ffv1", "pix_fmt": "gbrp16le", "frame_count": 12, "audio": []}
    manifest = {"schema": "factory.foreground.v1", "status": "READY", "full_decode_verified": True,
        "task_id": task["id"], "context_id": task["context"]["task_context"]["context_id"],
        "alpha_mode": "straight", "precision": {"RGB": "source 8bit; lossless RGB16 storage", "Alpha": "gray16le storage; source precision retained"},
        "rgb_source": "original RGB, uncomposited and not premultiplied", "source_path": str(directory / "source.mp4"),
        "source_sha256": file_hash(directory / "source.mp4"), "workflow_sha256": "f"*64,
        "workflow_source": "jianying_export_import",
        "rgb_sha256": file_hash(rgb), "alpha_sha256": file_hash(alpha), "media": media, "rgb_media": media,
        "alpha_media": {**media, "pix_fmt": "gray16le"}, "previews": [{"background": "black", "filename": "Preview_black.mp4",
            "sha256": file_hash(directory / "Preview_black.mp4"), "full_decode_verified": True}]}
    (directory / "manifest.json").write_text(json.dumps(manifest))
    reference = {"alpha_path": str(alpha), "alpha_sha256": manifest["alpha_sha256"], "manifest_path": str(directory / "manifest.json"),
        "alpha_mode": "straight", "source_sha256": manifest["source_sha256"], "workflow_sha256": manifest["workflow_sha256"],
        "preview_path": str(directory / "Preview_black.mp4"), "preview_sha256": manifest["previews"][0]["sha256"],
        "jianying_export_import": True}
    evidence = {"path": str(rgb), "sha256": manifest["rgb_sha256"],
                "source_system": "VideoFusionPersonImport", "legacy_reference": reference}
    def probe(path, **kwargs):
        if Path(path) == alpha:
            return manifest["alpha_media"]
        if Path(path).suffix == ".mp4":
            return {**media, "codec": "h264", "pix_fmt": "yuv420p"}
        return media
    return evidence, manifest, probe


class AssetRegistryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.settings = Settings(storage_root=self.root / "storage", legacy_tiktok_auto_root=self.root / "legacy", database_url="sqlite:///" + str(self.root / "registry.db"))
        self.repository = StateRepository(self.settings.database_url, SEED)
        self.addCleanup(self.repository.engine.dispose)
        self.registry = AssetRegistry(self.repository, self.settings)
        task = copy.deepcopy(self.repository.state()["tasks"][0])
        task.update(id="registry-unit", execution_mode="integration", source_video_id=None, created_at=now(), updated_at=now(),
            context={"task_context": {"context_id": "registry-unit-context"}}, collector_result={})
        self.repository.mutate(lambda state: state["tasks"].append(task))
        self.task = task
        self.evidence, self.manifest, self.probe = person_fixture(self.settings.storage_root / "mother", task)

    def register(self, **kwargs):
        return self.registry.register(self.task, self.evidence, "person", "run-unit", **kwargs)

    def test_person_ready_has_pair_manifest_and_verified_browser_preview(self):
        with patch("app.integrations.asset_registry.probe_media", side_effect=self.probe):
            asset = self.register()
            path, mime = self.registry.preview(asset["id"])
        self.assertEqual(asset["status"], "READY")
        self.assertTrue(asset["legacy_reference"]["full_decode_verified"])
        self.assertEqual(asset["legacy_reference"]["manifest_sha256"], file_hash(Path(self.evidence["legacy_reference"]["manifest_path"])))
        self.assertEqual(path.name, "Preview_black.mp4")
        self.assertEqual(mime, "video/mp4")

    def test_missing_or_false_contract_never_registers_ready(self):
        path = Path(self.evidence["legacy_reference"]["manifest_path"])
        before = self.repository.state()["assets"]
        for values in ({"full_decode_verified": False}, {"schema": "factory.composition.v1"}, {"alpha_mode": "premultiplied"},
                       {"precision": {}}, {"rgb_source": "already composited"}, {"task_id": "other-task"},
                       {"rgb_sha256": "0"*64}, {"media": {**self.manifest["media"], "frame_count": 11}}):
            path.write_text(json.dumps({**self.manifest, **values}))
            with patch("app.integrations.asset_registry.probe_media", side_effect=self.probe), self.assertRaises(ValueError):
                self.register()
            self.assertEqual(self.repository.state()["assets"], before)

    def test_missing_manifest_and_legacy_h264_composite_are_rejected(self):
        with patch("app.integrations.asset_registry.probe_media", side_effect=self.probe):
            original = self.evidence["legacy_reference"].pop("manifest_path")
            with self.assertRaisesRegex(ValueError, "PERSON_MANIFEST_REQUIRED"):
                self.register()
            self.evidence["legacy_reference"]["manifest_path"] = original
        media = {**self.manifest["rgb_media"], "codec": "h264", "pix_fmt": "yuv420p"}
        with patch("app.integrations.asset_registry.probe_media", side_effect=[media, self.manifest["alpha_media"]]), self.assertRaisesRegex(ValueError, "LOSSLESS"):
            self.register()

    def test_unknown_frame_count_fails_clearly_without_registering_ready(self):
        before = self.repository.state()["assets"]
        for media, alpha in (({key: value for key, value in self.manifest["rgb_media"].items() if key != "frame_count"}, self.manifest["alpha_media"]),
                             (self.manifest["rgb_media"], {**self.manifest["alpha_media"], "frame_count": None})):
            with patch("app.integrations.asset_registry.probe_media", side_effect=[media, alpha]), self.assertRaisesRegex(ValueError, "PERSON_FRAME_COUNT_REQUIRED"):
                self.register()
            self.assertEqual(self.repository.state()["assets"], before)

    def test_counted_video_duration_is_not_extended_by_audio_container(self):
        data = {"streams": [{"codec_type": "video", "width": 64, "height": 96, "avg_frame_rate": "6/1", "nb_read_frames": "12", "codec_name": "ffv1"},
                            {"codec_type": "audio", "codec_name": "aac", "duration": "2.3"}], "format": {"duration": "2.3"}}
        process = subprocess.CompletedProcess([], 0, json.dumps(data), "")
        with patch("app.integrations.asset_registry.subprocess.run", return_value=process):
            media = probe_media(self.evidence["path"], count_frames=True)
        self.assertEqual(media["duration"], 2)
        self.assertEqual(media["container_duration"], 2.3)
        self.assertEqual(media["audio"][0]["duration"], "2.3")

    def test_preview_channels_do_not_fabricate_or_serve_raw_ffv1(self):
        with patch("app.integrations.asset_registry.probe_media", side_effect=self.probe):
            asset = self.register()
            with self.assertRaises(HTTPException) as error:
                self.registry.preview(asset["id"], "source")
            self.assertEqual(error.exception.status_code, 404)
            with self.assertRaises(HTTPException) as error:
                self.registry.preview(asset["id"], "../../RGB.mkv")
            self.assertEqual(error.exception.status_code, 400)
            Path(self.evidence["legacy_reference"]["preview_path"]).write_bytes(b"tampered-preview")
            with self.assertRaises(HTTPException):
                self.registry.preview(asset["id"])

    def test_failed_relational_link_rolls_back_ready_asset(self):
        before = self.repository.state()["assets"]
        preview = Path(self.evidence["legacy_reference"]["preview_path"])
        with patch("app.integrations.asset_registry.probe_media", side_effect=self.probe), self.assertRaises(IntegrityError):
            self.registry.register(self.task, {"path": str(preview)}, "background", "run-background", prompt_id="missing-prompt-fk")
        self.assertEqual(self.repository.state()["assets"], before)

    def test_failure_after_asset_write_rolls_back_person_ready(self):
        before = self.repository.state()["assets"]
        with patch("app.integrations.asset_registry.probe_media", side_effect=self.probe), patch.object(self.repository, "_register_real_asset_links", side_effect=ValueError("unit-link-failure")), self.assertRaisesRegex(ValueError, "unit-link-failure"):
            self.register()
        self.assertEqual(self.repository.state()["assets"], before)

    def test_real_ffmpeg_rgb_alpha_pair_and_preview_pass_actual_counted_probe(self):
        directory = self.settings.storage_root / "actual-media"
        directory.mkdir()
        source = directory / "source.mp4"
        def run(arguments):
            subprocess.run(["ffmpeg", "-n", "-v", "error", *arguments], shell=False, check=True, capture_output=True, timeout=30)
        run(["-f", "lavfi", "-i", "color=orange:size=64x96:rate=6:duration=2", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(source)])
        run(["-i", str(source), "-c:v", "ffv1", "-level", "3", "-g", "1", "-pix_fmt", "gbrp16le", str(directory / "RGB.mkv")])
        run(["-f", "lavfi", "-i", "nullsrc=size=64x96:rate=6:duration=2,geq=lum=X/W*255", "-c:v", "ffv1", "-level", "3", "-g", "1", "-pix_fmt", "gray16le", str(directory / "Alpha.mkv")])
        run(["-i", str(directory / "RGB.mkv"), "-i", str(directory / "Alpha.mkv"), "-filter_complex",
             "[0:v]settb=expr=1/6,setpts=N[rgb];[1:v]settb=expr=1/6,setpts=N[a];[rgb][a]alphamerge[fg];color=black:size=64x96:rate=6:duration=2[bg];[bg][fg]overlay=shortest=1:format=auto,format=yuv420p[out]",
             "-map", "[out]", "-frames:v", "12", "-r", "6", "-fps_mode", "cfr", "-c:v", "libx264", str(directory / "Preview_black.mp4")])
        evidence, manifest, _probe = person_fixture(directory, self.task)
        manifest.update(rgb_media=probe_media(directory / "RGB.mkv", count_frames=True), alpha_media=probe_media(directory / "Alpha.mkv", count_frames=True))
        (directory / "manifest.json").write_text(json.dumps(manifest))
        asset = self.registry.register(self.task, evidence, "person", "real-media-unit")
        self.assertEqual(asset["probe_metadata"]["frame_count"], 12)
        self.assertEqual(self.registry.preview(asset["id"])[0].name, "Preview_black.mp4")
