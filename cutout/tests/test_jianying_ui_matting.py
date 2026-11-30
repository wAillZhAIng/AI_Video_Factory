import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import jianying_ui_matting as ui


class JianyingTimelineImportTests(unittest.TestCase):
    def test_default_import_root_is_the_one_exact_embedded_path(self):
        expected = (Path(__file__).resolve().parents[2] / ".runtime" / "cutout" / "imports").resolve()
        self.assertEqual(ui.IMPORT_DIR, expected)
        self.assertEqual(ui._resolve_import_dir(None), expected)
        with self.assertRaisesRegex(ValueError, "JIAN_YING_IMPORT_DIR_NOT_CANONICAL"):
            ui._resolve_import_dir("/tmp/unrelated-jianying-imports")
        with self.assertRaisesRegex(ValueError, "JIAN_YING_IMPORT_DIR_NOT_CANONICAL"):
            ui._resolve_import_dir(ui.RUNTIME_ROOT / "other-imports")

    def test_each_job_gets_unique_alias_and_collisions_are_not_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.mp4"
            source.write_bytes(b"source bytes")
            import_dir = root / "imports"

            with patch.object(ui, "CANONICAL_IMPORT_DIR", import_dir):
                first, digest = ui._make_import_link(source, "job-1")
                second, second_digest = ui._make_import_link(source, "job-2")
                self.assertNotEqual(first, second)
                self.assertEqual(first.resolve(), source.resolve())
                self.assertEqual(second.resolve(), source.resolve())
                self.assertEqual(digest, second_digest)

                collision = import_dir / f"vf_import_job-3_{digest[:12]}.mp4"
                collision.write_text("owned by another operation")
                with self.assertRaises(FileExistsError):
                    ui._make_import_link(source, "job-3")
                self.assertEqual(collision.read_text(), "owned by another operation")

    def test_timeline_probe_returns_only_requested_source_clip(self):
        with patch.object(ui, "_as", return_value=("120|240\n", "")) as run:
            self.assertEqual(ui._wait_source_timeline_clip("vf_import_job_abc123.mp4", tries=1), (120, 240))
            self.assertIn("MTLSVideoP", run.call_args.args[0])
            self.assertIn("vf_import_job_abc123.mp4", run.call_args.args[0])

    def test_timeline_probe_rejects_ambiguous_or_missing_source(self):
        with patch.object(ui, "_as", return_value=("10|20\n30|40\n", "")):
            with self.assertRaisesRegex(RuntimeError, "SOURCE_AMBIGUOUS"):
                ui._wait_source_timeline_clip("vf_import_job_abc123.mp4", tries=1)
        with patch.object(ui, "_as", return_value=("", "")), patch.object(ui.time, "sleep"):
            with self.assertRaisesRegex(TimeoutError, "SOURCE_UNVERIFIED"):
                ui._wait_source_timeline_clip("vf_import_job_abc123.mp4", poll=0, tries=2)

    def test_axpress_retries_transient_invalid_index_after_fresh_lookup(self):
        with patch.object(ui, "_elem_count", return_value=1), \
             patch.object(ui, "_as", side_effect=[("", "System Events error (-1719) invalid index"), ("", "")]) as run, \
             patch.object(ui, "_activate"), patch.object(ui.time, "sleep"):
            ui._perform("automation_VESettingPanelSubTabControl:keying")
        self.assertEqual(run.call_count, 2)


if __name__ == "__main__":
    unittest.main()
