"""Start the preview worker without requiring an obsolete matting model."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.integrations.videofusion_runtime import VideoFusionRuntime


class VideoFusionRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_preview_worker_starts_without_rvm_and_strips_inherited_model(self):
        with tempfile.TemporaryDirectory() as directory:
            studio = Path(directory).resolve() / "VideoAutomationStudio"
            root = studio / "cutout"
            for name in (".venv/bin/python", "server/main.py", "build/runtime/ffmpeg", "build/runtime/ffprobe"):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("fixture")
            settings = SimpleNamespace(app_mode="integration", integration_dry_run=False,
                legacy_tiktok_auto_root=studio / "collector", storage_root=studio / ".runtime" / "storage")
            with patch("app.integrations.videofusion_runtime.STUDIO_ROOT", studio), patch.dict(
                    "os.environ", {"FACTORY_MANAGE_VIDEOFUSION": "1", "FACTORY_VIDEOFUSION_ROOT": str(root),
                                   "VIDEOSTUDIO_MATTING_MODEL": "/old/rvm.onnx"}):
                service = VideoFusionRuntime(settings)

                async def finish():
                    service.stop.set()

                process = SimpleNamespace(wait=AsyncMock(side_effect=finish), returncode=0, stdin=None)
                with patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)) as spawn:
                    await service._watch()
                environment = spawn.call_args.kwargs["env"]
                self.assertEqual(environment["VIDEOFUSION_MATTING_BACKEND"], "jianying-fine")
                self.assertNotIn("VIDEOSTUDIO_MATTING_MODEL", environment)
                self.assertIn("--cutout-only", spawn.call_args.args)
                self.assertFalse((root / "models/rvm_mobilenetv3_fp32.onnx").exists())

    async def test_worker_uses_only_embedded_cutout_and_canonical_runtime_roots(self):
        with tempfile.TemporaryDirectory() as directory:
            studio = Path(directory).resolve() / "VideoAutomationStudio"
            root = studio / "cutout"
            for name in (".venv/bin/python", "server/main.py", "build/runtime/ffmpeg", "build/runtime/ffprobe"):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("fixture")
            runtime = studio / ".runtime"
            settings = SimpleNamespace(app_mode="integration", integration_dry_run=False,
                legacy_tiktok_auto_root=studio / "collector", storage_root=runtime / "storage")
            inherited_data = studio / "elsewhere" / "cutout"
            inherited_approved = studio / "elsewhere" / "approved"
            with patch("app.integrations.videofusion_runtime.STUDIO_ROOT", studio), patch.dict(
                    "os.environ", {"FACTORY_MANAGE_VIDEOFUSION": "1", "FACTORY_VIDEOFUSION_ROOT": str(root),
                                   "VIDEOSTUDIO_DATA_DIR": str(inherited_data),
                                   "VIDEOFUSION_APPROVED_ROOT": str(inherited_approved)}):
                service = VideoFusionRuntime(settings)

                async def finish():
                    service.stop.set()

                process = SimpleNamespace(wait=AsyncMock(side_effect=finish), returncode=0, stdin=None)
                with patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)) as spawn:
                    await service._watch()
            environment = spawn.call_args.kwargs["env"]
            self.assertEqual(service.root, root.resolve())
            self.assertEqual(environment["VIDEOSTUDIO_DATA_DIR"], str(runtime / "cutout"))
            self.assertEqual(environment["VIDEOFUSION_APPROVED_ROOT"], str(runtime / "approved"))

    def test_external_videofusion_root_is_rejected_instead_of_becoming_a_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            studio = Path(directory).resolve() / "VideoAutomationStudio"
            settings = SimpleNamespace(app_mode="integration", integration_dry_run=False,
                legacy_tiktok_auto_root=studio / "collector", storage_root=studio / ".runtime" / "storage")
            with patch("app.integrations.videofusion_runtime.STUDIO_ROOT", studio), patch.dict(
                    "os.environ", {"FACTORY_MANAGE_VIDEOFUSION": "1",
                                   "FACTORY_VIDEOFUSION_ROOT": str(studio / "external-videofusion")}, clear=False):
                with self.assertRaisesRegex(ValueError, "FACTORY_VIDEOFUSION_ROOT"):
                    VideoFusionRuntime(settings)

