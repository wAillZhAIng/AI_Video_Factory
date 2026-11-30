"""Pure regression tests; no native UI or production actions are executed."""
import subprocess
import unittest
from unittest.mock import patch

import jianying_ui_matting as ui


class JianyingAXHelperTests(unittest.TestCase):
    def test_count_filters_elements_before_counting_and_targets_editor(self):
        with patch.object(ui, "_as", return_value=("1", "")) as run:
            self.assertEqual(ui._elem_count("keying"), 1)
        script = run.call_args.args[0]
        self.assertIn('count of (static texts of window "剪映专业版" whose', script)
        self.assertIn('description is "keying"', script)

    def test_count_does_not_turn_localized_accessibility_failure_into_absence(self):
        with patch.object(ui, "_as", return_value=("", "不能获得元素。(-1723)")):
            with self.assertRaisesRegex(RuntimeError, "-1723"):
                ui._elem_count("keying")

    def test_invalid_count_response_is_not_reported_as_zero(self):
        with patch.object(ui, "_as", return_value=("missing value", "")):
            with self.assertRaises(RuntimeError):
                ui._elem_count("keying")

    def test_successful_press_targets_named_editor_not_unnamed_window(self):
        with patch.object(ui, "_as", return_value=("", "")) as run:
            ui._perform("keying")
        self.assertIn('entire contents of window "剪映专业版"', run.call_args.args[0])

    def test_press_does_not_report_localized_failure_as_success(self):
        with patch.object(ui, "_as", return_value=("", "不能获得元素。(-1723)")):
            with self.assertRaisesRegex(RuntimeError, "-1723"):
                ui._perform("keying")

    def test_position_and_prefix_resolve_named_editor(self):
        for method, response in ((ui._elem_pos, "120, 240"), (ui._find_prefix, "keying")):
            with self.subTest(method=method.__name__):
                with patch.object(ui, "_as", return_value=(response, "")) as run:
                    method("keying")
                self.assertIn('window "剪映专业版"', run.call_args.args[0])

    def test_prefix_does_not_swallow_localized_accessibility_failure(self):
        with patch.object(ui, "_as", return_value=("", "不能获得元素。(-1723)")):
            with self.assertRaisesRegex(RuntimeError, "-1723"):
                ui._find_prefix("keying")

    def test_failed_mouse_event_process_is_not_reported_as_success(self):
        result = subprocess.CompletedProcess(["swift"], 1, b"", b"event permission denied")
        with patch.object(ui.Path, "write_text"), patch.object(ui.subprocess, "run", return_value=result):
            with self.assertRaisesRegex(RuntimeError, "JIAN_YING_CLICK_FAILED"):
                ui._swift_click(120, 240)
