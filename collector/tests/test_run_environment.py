import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from run import load_environment, main


class RunEnvironmentTest(unittest.TestCase):
    def test_missing_config_fails_closed_before_browser_or_paid_steps(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch("run.__file__", str(Path(directory) / "run.py")), \
                patch("sys.argv", ["run.py"]), patch("run.Pipeline") as pipeline:
            self.assertEqual(main(), 2)
            pipeline.assert_not_called()

    def test_only_project_local_env_is_loaded_without_overriding_shell(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".env").write_text(
                "TIKTOK_AUTO_PRODUCT_VISION_API_KEY=file-value\n"
                "TIKTOK_AUTO_SEMANTIC_VISION_API_KEY='semantic-value'\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"TIKTOK_AUTO_PRODUCT_VISION_API_KEY": "shell-value"}, clear=False):
                load_environment(root)
                self.assertEqual(os.environ["TIKTOK_AUTO_PRODUCT_VISION_API_KEY"], "shell-value")
                self.assertEqual(os.environ["TIKTOK_AUTO_SEMANTIC_VISION_API_KEY"], "semantic-value")


if __name__ == "__main__":
    unittest.main()
