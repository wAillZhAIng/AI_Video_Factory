"""Regression boundary: active rendering must not import retired Comfy cutout code."""
from pathlib import Path
import unittest


class MediaContractBoundaryTests(unittest.TestCase):
    def test_active_factory_workers_depend_on_neutral_media_contract(self):
        backend = Path(__file__).resolve().parents[1]
        contract = backend / "app" / "integrations" / "media_contract.py"
        compose = backend / "app" / "integrations" / "legacy" / "videofusion_compose_worker.py"
        preview = backend / "app" / "integrations" / "legacy" / "alpha_preview_worker.py"

        self.assertTrue(contract.is_file())
        for source in (compose, preview):
            text = source.read_text(encoding="utf-8")
            self.assertIn("app.integrations.media_contract", text)
            self.assertNotIn("comfy_asset_worker", text)

    def test_neutral_contract_has_no_model_or_queue_dependency(self):
        contract = (Path(__file__).resolve().parents[1] / "app" / "integrations" / "media_contract.py").read_text(encoding="utf-8")
        for retired_import in (
            "from app.integrations.comfy",
            "from app.integrations.videofusion",
            "from app.integrations.legacy",
            "import comfy",
            "import rvm",
        ):
            self.assertNotIn(retired_import, contract.casefold())


if __name__ == "__main__":
    unittest.main()
