import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.config import Settings
from app.runtime_paths import relocated_collector, venv_python


class CollectorPathRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.sibling = Path(temporary.name) / "TikTok_Auto"
        for name in ("src/config.py", "src/browser.py", "src/pipeline.py", "config.yaml"):
            file = self.sibling / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.touch()
        (self.sibling / "chrome-profile").mkdir()
        venv_python(self.sibling).parent.mkdir(parents=True)
        venv_python(self.sibling).symlink_to(sys.executable)
        self.old = Path("/Users/factory-migration-fixture-absent/TikTok_Auto")

    def test_old_home_and_python_rebase_together(self):
        self.assertEqual(relocated_collector(self.old, venv_python(self.old), self.sibling),
                         (self.sibling, venv_python(self.sibling)))

    def test_settings_resolves_migration_before_constructing_adapters(self):
        with patch("app.config.PROJECT_ROOT", self.sibling.parent / "AI_Video_Factory"), patch.dict(os.environ, {}, clear=True):
            settings = Settings(_env_file=None, legacy_tiktok_auto_root=self.old,
                                legacy_tiktok_auto_python=venv_python(self.old))
        self.assertEqual(settings.legacy_tiktok_auto_root, self.sibling)
        self.assertEqual(settings.legacy_tiktok_auto_python, venv_python(self.sibling))

    def test_existing_root_and_custom_python_are_never_replaced(self):
        self.assertEqual(relocated_collector(self.sibling, None, self.sibling.parent / "other"), (self.sibling, None))
        custom = Path("/custom/collector-python")
        self.assertEqual(relocated_collector(self.old, custom, self.sibling), (self.sibling, custom))

    def test_arbitrary_missing_path_is_not_a_home_migration(self):
        root = Path("/opt/custom/TikTok_Auto")
        self.assertEqual(relocated_collector(root, None, self.sibling), (root, None))

    def test_missing_original_profile_prevents_automatic_rebase(self):
        (self.sibling / "chrome-profile").rmdir()
        self.assertEqual(relocated_collector(self.old, None, self.sibling), (self.old, None))

    def test_incomplete_candidate_prevents_automatic_rebase(self):
        (self.sibling / "src/browser.py").unlink()
        self.assertEqual(relocated_collector(self.old, None, self.sibling), (self.old, None))


if __name__ == "__main__":
    unittest.main()
