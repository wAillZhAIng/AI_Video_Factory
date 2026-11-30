"""Real server entrypoints cannot inherit a stale mock/dry-run environment."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import config


class RuntimeExecutionTests(unittest.TestCase):
    def test_settings_default_to_real_without_enabling_recovery(self):
        with patch.dict(os.environ, {}, clear=True):
            settings = config.Settings(_env_file=None)
        self.assertEqual(settings.app_mode, 'integration')
        self.assertFalse(settings.integration_dry_run)
        self.assertFalse(settings.automatic_recovery_enabled)
        self.assertFalse(settings.external_recovery_enabled)
        self.assertFalse(settings.production_recovery_enabled)

    def test_runtime_loader_overrides_old_environment_and_dotenv_modes(self):
        with tempfile.TemporaryDirectory() as temporary:
            dotenv = Path(temporary) / '.env'
            dotenv.write_text('APP_MODE=mock\nINTEGRATION_DRY_RUN=true\n')
            with patch.dict(os.environ, {'APP_MODE': 'mock', 'INTEGRATION_DRY_RUN': 'true'}):
                settings = config.load_runtime_settings(_env_file=dotenv)
        self.assertEqual(settings.app_mode, 'integration')
        self.assertFalse(settings.integration_dry_run)
        self.assertTrue(settings.production_recovery_enabled)
        self.assertFalse(settings.automatic_recovery_enabled)
        self.assertFalse(settings.external_recovery_enabled)

    def test_explicit_test_configuration_can_still_isolate_providers(self):
        settings = config.Settings(_env_file=None, app_mode='mock', integration_dry_run=True)
        self.assertEqual(settings.app_mode, 'mock')
        self.assertTrue(settings.integration_dry_run)

    def test_paused_recovery_skips_existing_approval_but_accepts_new_or_changed_packets(self):
        import asyncio
        import json
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from app.integrations.videofusion_import import VideoFusionImportService

        async def exercise(root):
            service = VideoFusionImportService.__new__(VideoFusionImportService)
            service.root = root
            service.settings = SimpleNamespace(automatic_recovery_enabled=False, production_recovery_enabled=True)
            service._stop = asyncio.Event()
            service._seen = {}
            service._retry_after = {}
            service.import_packet = AsyncMock()
            old = root / ('a' * 64) / 'videofusion_approval.json'
            old.parent.mkdir()
            old.write_text(json.dumps({'video_fusion_review': {'reviewed_at': 999}}))
            new = root / ('b' * 64) / 'videofusion_approval.json'
            delayed = root / ('c' * 64) / 'videofusion_approval.json'
            ticks = 0

            async def next_tick(awaitable, *, timeout):
                nonlocal ticks
                awaitable.close()
                ticks += 1
                if ticks == 1:
                    service.import_packet.assert_not_awaited()
                    new.parent.mkdir()
                    new.write_text(json.dumps({'video_fusion_review': {'reviewed_at': 1001}}))
                    delayed.parent.mkdir()
                    delayed.write_text(json.dumps({'video_fusion_review': {'reviewed_at': 999}}))
                elif ticks == 2:
                    self.assertEqual([call.args[0] for call in service.import_packet.await_args_list], [new])
                    old.write_text(json.dumps({'video_fusion_review': {'reviewed_at': 1002}}))
                else:
                    service._stop.set()

            with patch('app.integrations.videofusion_import.asyncio.wait_for', side_effect=next_tick), \
                    patch('time.time', return_value=1000):
                await service.watch()
            self.assertEqual([call.args[0] for call in service.import_packet.await_args_list], [new, old])

        with tempfile.TemporaryDirectory() as temporary:
            asyncio.run(exercise(Path(temporary).resolve()))

    def test_watch_review_time_must_be_finite_numeric_and_current(self):
        import json
        from app.integrations.videofusion_import import VideoFusionImportService
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            service = VideoFusionImportService.__new__(VideoFusionImportService)
            service.root = root
            packet = root / 'videofusion_approval.json'
            for stamp in (None, True, '1001', float('nan'), float('inf'), 10 ** 400, 999, 1000, 1001.5):
                with self.subTest(stamp=stamp):
                    packet.write_text(json.dumps({'video_fusion_review': {'reviewed_at': stamp}}))
                    self.assertEqual(service._approved_since(packet, 1000),
                                     type(stamp) in (int, float) and stamp in (1000, 1001.5))
            packet.write_bytes(b' ' * (256 * 1024 + 1))
            with self.assertRaisesRegex(ValueError, 'packet too large'):
                service._approved_since(packet, 1000)

    def test_explicit_recovery_still_processes_existing_approval(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from app.integrations.videofusion_import import VideoFusionImportService

        async def exercise(root):
            service = VideoFusionImportService.__new__(VideoFusionImportService)
            service.root = root
            service.settings = SimpleNamespace(automatic_recovery_enabled=True, production_recovery_enabled=True)
            service._stop = asyncio.Event()
            service._seen = {}
            service._retry_after = {}
            old = root / ('a' * 64) / 'videofusion_approval.json'
            old.parent.mkdir()
            old.write_text('old approval')
            service.import_packet = AsyncMock(side_effect=lambda packet: service._stop.set())
            await service.watch()
            service.import_packet.assert_awaited_once_with(old)

        with tempfile.TemporaryDirectory() as temporary:
            asyncio.run(exercise(Path(temporary).resolve()))

    def test_default_app_health_is_real_even_with_old_environment(self):
        from app.main import create_app
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            environment = {'APP_MODE': 'mock', 'INTEGRATION_DRY_RUN': 'true',
                'DATABASE_URL': 'sqlite:///' + str(root / 'isolated.db'),
                'STORAGE_ROOT': str(root / 'storage'), 'AUTOMATIC_RECOVERY_ENABLED': 'false',
                'EXTERNAL_RECOVERY_ENABLED': 'false', 'PRODUCTION_RECOVERY_ENABLED': 'false'}
            with patch.dict(os.environ, environment):
                app = create_app()
            # No lifespan: this tests the real HTTP boundary without launching watchers/providers.
            client = TestClient(app)
            try:
                health = client.get('/api/health').json()
                self.assertEqual(health['app_mode'], 'integration')
                self.assertFalse(health['integration_dry_run'])
                self.assertTrue(health['production_execution_enabled'])
                self.assertFalse(health['automatic_recovery_enabled'])
            finally:
                client.close()
                app.state.repository.engine.dispose()


if __name__ == '__main__':
    unittest.main()
