import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

import jianying_ui_matting as ui
from matting_queue import MattingQueue


class JianyingAntiHangTests(unittest.TestCase):
    def test_direct_open_media_tiles_uses_swift_ax_not_osascript(self):
        fake_rows = [
            {"role": "AXButton", "title": "", "description": "material.library.item.clip.mp4", "value": "clip.mp4", "actions": "AXPress,AXShowMenu", "rect": "10,20,100,80"},
            {"role": "AXStaticText", "title": "", "description": "material.library.item.clip.apply", "value": "clip.mp4", "actions": "", "rect": "10,20,100,80"},
            {"role": "AXStaticText", "title": "", "description": "unrelated", "value": "", "actions": "", "rect": "0,0,0,0"},
        ]
        with patch.object(ui, "_as", side_effect=AssertionError("must not call osascript")), \
             patch.object(ui, "_swift_ax_query", return_value=fake_rows) as swift_mock:
            tiles = ui._direct_open_media_tiles()
        swift_mock.assert_called_once()
        self.assertEqual(len(tiles), 2)
        self.assertEqual(tiles[0]["role"], "AXButton")
        self.assertEqual(tiles[0]["actions"], ("AXPress",))
        self.assertEqual(tiles[1]["role"], "AXStaticText")

    def test_export_dialog_controls_and_matting_snapshot_use_swift_ax(self):
        with patch.object(ui, "_as", side_effect=AssertionError("must not call osascript")), \
             patch.object(ui, "_swift_ax_query", return_value=[
                 {"role": "AXButton", "title": "ExportOkBtn", "description": "ExportOkBtn", "value": "", "actions": "AXPress", "rect": "1,1,10,10"}
             ]) as swift_mock:
            controls = ui._export_dialog_controls("导出-draft")
        self.assertEqual(controls, [{"role": "AXButton", "name": "ExportOkBtn", "description": "ExportOkBtn", "value": ""}])
        self.assertEqual(swift_mock.call_args.kwargs.get("window_title"), "导出-draft")

        with patch.object(ui, "_as", side_effect=AssertionError("must not call osascript")), \
             patch.object(ui, "_swift_ax_query", return_value=[
                 {"role": "AXStaticText", "title": "", "description": "automationaiMattingComplete", "value": "100%", "actions": "", "rect": "0,0,1,1"}
             ]):
            snap = ui._matting_ui_snapshot()
        self.assertEqual(snap["complete_markers"], ["automationaiMattingComplete|100%"])

    def test_perform_falls_back_to_swift_click_on_osascript_timeout(self):
        with patch.object(ui, "_as", side_effect=subprocess.TimeoutExpired(["osascript"], 20)), \
             patch.object(ui, "_click_ax_desc_center", return_value=True) as fallback:
            ui._perform("keying")
        fallback.assert_called_once_with("keying")

    def test_transient_ui_error_prefixes_cover_osascript_and_ax_timeouts(self):
        for sample in (
            "Command '['osascript', '-e', '...']' timed out after 30 seconds",
            "JIAN_YING_MEDIA_BIN_QUERY_FAILED: timeout",
            "JIAN_YING_EXPORT_AX_QUERY_FAILED: timeout",
            "JIAN_YING_AX_UNRESPONSIVE",
        ):
            self.assertTrue(
                any(sample.startswith(p) for p in MattingQueue._TRANSIENT_UI_ERROR_PREFIXES),
                f"Expected transient prefix match for {sample}",
            )

    def test_max_clips_per_draft_reduced_to_prevent_bloat(self):
        self.assertLessEqual(ui._MAX_CLIPS_PER_DRAFT, 2)
