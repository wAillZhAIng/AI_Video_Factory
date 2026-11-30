"""The automatic Jianying import must not depend on manual-compose code."""
from pathlib import Path
from types import SimpleNamespace
import unittest

from app.integrations.jianying_export_import import JianyingExportPersonImporter
from app.integrations.videofusion_import import VideoFusionImportService


class JianyingExportImportBoundaryTests(unittest.TestCase):
    def test_new_constructor_builds_a_jianying_owned_importer(self):
        production = SimpleNamespace(repository=object(), settings=object(), registry=object())
        service = VideoFusionImportService(object(), production, object())
        self.assertIsInstance(service.person_importer, JianyingExportPersonImporter)
        self.assertFalse(hasattr(service, "manual_compose"))

    def test_no_manual_compose_import_or_call_remains_on_the_live_path(self):
        root = Path(__file__).resolve().parents[1] / "app" / "integrations"
        importer = (root / "videofusion_import.py").read_text(encoding="utf-8")
        export_importer = (root / "jianying_export_import.py").read_text(encoding="utf-8")
        evidence_worker = (root / "jianying_export_evidence_worker.py").read_text(encoding="utf-8")
        self.assertNotIn("app.integrations.manual_compose", importer)
        self.assertNotIn("ManualComposeService", importer)
        self.assertIn("jianying_export_evidence_worker.py", export_importer)
        self.assertNotIn("manual_import_evidence_worker", export_importer)
        self.assertNotIn("comfy_asset_worker", export_importer)
        self.assertIn("app.integrations.media_contract", evidence_worker)
        self.assertNotIn("comfy_asset_worker", evidence_worker)
        self.assertNotIn("manual_import", evidence_worker.casefold())
        self.assertNotIn("ManualCompose", evidence_worker)


if __name__ == "__main__":
    unittest.main()
