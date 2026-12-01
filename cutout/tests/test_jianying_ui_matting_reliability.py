"""Regression contracts for reliable Jianying timeline import and export."""
from __future__ import annotations

import hashlib
import inspect
import json
import tempfile
import time
import unittest
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import jianying_ui_matting as ui


def _write_valid_pixel_masks(root: Path, *, frame_count: int = 10, fps: float = 10.0):
    mask_dir = root / "mask"
    mask_dir.mkdir(parents=True, exist_ok=True)
    timestamps = []
    for index in range(frame_count):
        timestamp = round(index / fps * 1_000_000)
        timestamps.append(timestamp)
        (mask_dir / str(timestamp)).write_bytes(bytes(range(256)) * (ui._PIXEL_MASK_BYTES // 256))
    mocf = {"desc": {"num": frame_count}, "data": ",".join(map(str, timestamps))}
    mocf_path = root / "mocf"
    mocf_path.write_text(__import__("json").dumps(mocf))
    return sorted(mask_dir.iterdir(), key=lambda path: int(path.name)), mocf_path


class JianyingImportCopyTests(unittest.TestCase):
    def test_import_alias_is_a_real_mp4_copy_not_a_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "original-without-extension"
            payload = b"fixture video bytes"
            source.write_bytes(payload)

            with patch.object(ui, "CANONICAL_IMPORT_DIR", root / "imports"):
                imported, digest = ui._make_import_copy(source, "job-123")

            self.assertEqual(imported.suffix.lower(), ".mp4")
            self.assertFalse(imported.is_symlink())
            self.assertTrue(imported.is_file())
            self.assertEqual(imported.read_bytes(), payload)
            self.assertEqual(digest, ui._sha256_file(source))

    def test_default_element_wait_has_no_fixed_poll_ceiling(self):
        with patch.object(ui, "_elem_count", side_effect=[0] * 95 + [1]) as count, \
             patch.object(ui.time, "sleep"):
            ui._wait_elem("automationready", poll=0)
        self.assertEqual(count.call_count, 96)


class JianyingDirectOpenReceiptTests(unittest.TestCase):
    def test_direct_open_wait_restores_named_media_library_before_searching(self):
        label = "vf_import_job_direct_a1b2c3d4e5f6.mp4"
        tile = {
            "role": "AXButton",
            "description": f"material.library.item.opaque.{label}.apply",
            "value": "",
            "actions": ("AXPress",),
        }
        with patch.object(ui, "_show_media_library", return_value=True) as show_library, \
             patch.object(ui, "_direct_open_media_tiles", side_effect=[[], [tile]]), \
             patch.object(ui, "_set_media_bin_search", return_value=True) as search, \
             patch.object(ui.time, "sleep"):
            result = ui._wait_for_exact_direct_open_media_tile(label, poll=0, tries=2)
        self.assertEqual(result, tile)
        show_library.assert_called_once_with()
        search.assert_called_once_with(Path(label).stem)

    def test_missing_direct_open_receipt_never_invokes_legacy_timeline_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = b"source bytes"
            source = root / "source.mp4"
            source.write_bytes(payload)
            digest = hashlib.sha256(payload).hexdigest()
            copy = root / f"vf_import_job_123_{digest[:12]}.mp4"
            copy.write_bytes(payload)
            source_info = {
                "duration": 1.0, "width": 720, "height": 1280,
                "frames": 30, "fps": 30.0,
            }
            with patch.object(ui, "CANONICAL_IMPORT_DIR", root), \
                 patch.object(ui, "_source_video_info", return_value=source_info), \
                 patch.object(ui, "_activate"), \
                 patch.object(ui, "_make_import_copy", return_value=(copy, digest)), \
                 patch.object(ui, "_active_draft_root", return_value=root / "draft"), \
                 patch.object(ui, "_draft_timeline_snapshot", return_value={"timeline_ids": frozenset(), "active_id": "", "names": {}}), \
                 patch.object(ui, "_direct_open_media_tile_already_present", return_value=False), \
                 patch.object(ui.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                 patch.object(ui, "_wait_open_event_timeline_created", side_effect=TimeoutError("no direct tile")):
                with self.assertRaisesRegex(RuntimeError, "OPEN_EVENT_TIMELINE_UNVERIFIED"):
                    ui._trigger_fine_matting(source, job_id="job_123", ffprobe="ffprobe")

    def test_direct_receipt_failure_never_scans_legacy_clip_or_falls_back_to_media_bin(self):
        """An unproven direct-open event cannot exercise any legacy route."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = b"source bytes"
            source = root / "source.mp4"
            source.write_bytes(payload)
            digest = hashlib.sha256(payload).hexdigest()
            copy = root / f"vf_import_job_direct_{digest[:12]}.mp4"
            copy.write_bytes(payload)
            source_info = {
                "duration": 1.0, "width": 720, "height": 1280,
                "frames": 30, "fps": 30.0,
            }
            with patch.object(ui, "CANONICAL_IMPORT_DIR", root), \
                 patch.object(ui, "_source_video_info", return_value=source_info), \
                 patch.object(ui, "_activate"), \
                 patch.object(ui, "_make_import_copy", return_value=(copy, digest)), \
                 patch.object(ui, "_active_draft_root", return_value=root / "draft"), \
                 patch.object(ui, "_draft_timeline_snapshot", return_value={"timeline_ids": frozenset(), "active_id": "", "names": {}}), \
                 patch.object(ui, "_direct_open_media_tile_already_present", return_value=False), \
                 patch.object(ui.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                 patch.object(ui, "_wait_open_event_timeline_created", side_effect=TimeoutError("direct evidence pending")):
                with self.assertRaisesRegex(RuntimeError, "OPEN_EVENT_TIMELINE_UNVERIFIED"):
                    ui._trigger_fine_matting(source, job_id="job_direct", ffprobe="ffprobe")

    def test_direct_open_tile_selector_accepts_pressed_button_without_context_menu(self):
        label = "vf_import_job_direct_a1b2c3d4e5f6.mp4"
        rows = [
            {
                "role": "AXStaticText",
                "description": f"material.library.item.opaque.{label}.apply",
                "value": "",
                "actions": (),
            },
            {
                "role": "AXButton",
                "description": f"material.library.item.opaque.{label}.apply",
                "value": "",
                "actions": ("AXPress",),
            },
        ]
        matches = ui._direct_open_media_tile_matches(rows, label)
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["role"], "AXButton")

    def test_direct_open_project_transition_binds_exact_tile_and_new_active_timeline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = b"source bytes"
            digest = hashlib.sha256(payload).hexdigest()
            copy = root / f"vf_import_job_direct_{digest[:12]}.mp4"
            copy.write_bytes(payload)
            timeline_id = "new-timeline"
            timeline_info = root / "Timelines" / timeline_id / "draft_info.json"
            timeline_info.parent.mkdir(parents=True)
            timeline_info.write_text("encrypted-but-nonempty")
            before = {"timeline_ids": frozenset({"old-timeline"}), "active_id": "old-timeline", "names": {"old-timeline": "时间线01"}}
            after = {"timeline_ids": frozenset({"old-timeline", timeline_id}), "active_id": timeline_id, "names": {timeline_id: "时间线02"}}
            media_tile = {
                "role": "AXButton",
                "description": f"material.library.item.opaque.{copy.name}.apply",
                "value": "",
                "actions": ("AXPress",),
            }
            with patch.object(ui, "CANONICAL_IMPORT_DIR", root), \
                 patch.object(ui, "_wait_for_exact_direct_open_media_tile", return_value=media_tile), \
                 patch.object(ui, "_draft_timeline_snapshot", return_value=after):
                evidence = ui._wait_open_event_timeline_created(
                    root, before, copy, digest, tries=1,
                )
        self.assertEqual(evidence["timeline_id"], timeline_id)
        self.assertEqual(evidence["active_after"], timeline_id)
        self.assertEqual(evidence["source_label"], copy.name)
        self.assertEqual(evidence["source_sha256"], digest)
        self.assertEqual(evidence["source_tile_role"], "AXButton")

    def test_direct_open_metadata_evidence_skips_media_menu_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.mp4"
            payload = b"source bytes"
            source.write_bytes(payload)
            digest = hashlib.sha256(payload).hexdigest()
            copy = root / f"vf_import_job_direct_{digest[:12]}.mp4"
            copy.write_bytes(payload)
            draft = root / "draft"
            draft.mkdir()
            source_info = {"duration": 1.0, "width": 720, "height": 1280, "frames": 30, "fps": 30.0}
            fine_readback = {"fine_option_selected": {"literal": "精细", "selected": "true", "actions": "AXPress"}}
            direct_evidence = {"timeline_id": "new", "source_label": copy.name, "direct_open_event": True}
            with patch.object(ui, "CANONICAL_IMPORT_DIR", root), \
                 patch.object(ui, "_source_video_info", return_value=source_info), \
                 patch.object(ui, "_activate"), \
                 patch.object(ui, "_make_import_copy", return_value=(copy, digest)), \
                 patch.object(ui, "_active_draft_root", return_value=draft), \
                 patch.object(ui, "_draft_timeline_snapshot", return_value={"timeline_ids": frozenset(), "active_id": "", "names": {}}), \
                 patch.object(ui, "_direct_open_media_tile_already_present", return_value=False), \
                 patch.object(ui.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                 patch.object(ui, "_wait_open_event_timeline_created", return_value=direct_evidence), \
                 patch.object(ui, "_elem_count", return_value=1), \
                 patch.object(ui, "_snapshot_matting_tree", return_value={}), \
                 patch.object(ui, "_matting_ui_snapshot", return_value={"complete_markers": [], "controls": []}), \
                 patch.object(ui, "_activate_verified_fine_matting", return_value=fine_readback), \
                 patch.object(ui.time, "monotonic", return_value=42.5), \
                 patch.object(ui.time, "time_ns", return_value=200):
                receipt = ui._trigger_fine_matting(source, job_id="job_direct", ffprobe="ffprobe")
        self.assertEqual(receipt["timeline_clip_match"], "exact_direct_open_tile_and_active_timeline_receipt")
        self.assertTrue(receipt["timeline_evidence"]["direct_open_event"])

    def test_direct_open_receipt_rejects_absent_nonactive_or_ambiguous_evidence(self):
        """Fine may not start unless the direct receipt is complete and unique."""
        cases = (
            (TimeoutError("JIAN_YING_MEDIA_BIN_SOURCE_NOT_VISIBLE"), "OPEN_EVENT_TIMELINE_UNVERIFIED"),
            (RuntimeError("JIAN_YING_TIMELINE_SOURCE_NOT_ACTIVE"), "TIMELINE_SOURCE_NOT_ACTIVE"),
            (RuntimeError("JIAN_YING_MEDIA_BIN_SOURCE_AMBIGUOUS count=2"), "MEDIA_BIN_SOURCE_AMBIGUOUS"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.mp4"
            payload = b"source bytes"
            source.write_bytes(payload)
            digest = hashlib.sha256(payload).hexdigest()
            copy = root / f"vf_import_job_direct_{digest[:12]}.mp4"
            copy.write_bytes(payload)
            draft = root / "draft"
            draft.mkdir()
            source_info = {
                "duration": 1.0, "width": 720, "height": 1280,
                "frames": 30, "fps": 30.0,
            }
            for direct_error, expected in cases:
                with self.subTest(expected=expected), \
                     patch.object(ui, "CANONICAL_IMPORT_DIR", root), \
                     patch.object(ui, "_source_video_info", return_value=source_info), \
                     patch.object(ui, "_activate"), \
                     patch.object(ui, "_make_import_copy", return_value=(copy, digest)), \
                     patch.object(ui, "_active_draft_root", return_value=draft), \
                     patch.object(ui, "_draft_timeline_snapshot", return_value={"timeline_ids": frozenset(), "active_id": "", "names": {}}), \
                     patch.object(ui, "_direct_open_media_tile_already_present", return_value=False), \
                     patch.object(ui.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                     patch.object(ui, "_wait_open_event_timeline_created", side_effect=direct_error), \
                     patch.object(ui, "_activate_verified_fine_matting") as activate_fine:
                    with self.assertRaisesRegex(RuntimeError, expected):
                        ui._trigger_fine_matting(source, job_id="job_direct", ffprobe="ffprobe")
                activate_fine.assert_not_called()

    def test_changed_copy_never_reaches_open_or_timeline_action(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.mp4"
            source.write_bytes(b"original source")
            expected_payload = b"expected source identity"
            digest = hashlib.sha256(expected_payload).hexdigest()
            copy = root / f"vf_import_job_456_{digest[:12]}.mp4"
            copy.write_bytes(b"copy changed after receipt")
            source_info = {
                "duration": 1.0, "width": 720, "height": 1280,
                "frames": 30, "fps": 30.0,
            }
            with patch.object(ui, "CANONICAL_IMPORT_DIR", root), \
                 patch.object(ui, "_source_video_info", return_value=source_info), \
                 patch.object(ui, "_activate"), \
                 patch.object(ui, "_make_import_copy", return_value=(copy, digest)), \
                 patch.object(ui, "_active_draft_root", return_value=root / "draft"), \
                 patch.object(ui, "_draft_timeline_snapshot", return_value={"timeline_ids": frozenset(), "active_id": "", "names": {}}), \
                 patch.object(ui, "_direct_open_media_tile_already_present", return_value=False), \
                 patch.object(ui.subprocess, "run") as open_command:
                with self.assertRaisesRegex(RuntimeError, "IMPORT_COPY_HASH_MISMATCH"):
                    ui._trigger_fine_matting(source, job_id="job_456", ffprobe="ffprobe")
        open_command.assert_not_called()

class JianyingFineModeSafetyTests(unittest.TestCase):
    """Offline contracts for the AX-only intelligent/Fine transition."""

    @staticmethod
    def _source_info():
        return {
            "duration": 1.0,
            "width": 720,
            "height": 1280,
            "frames": 30,
            "fps": 30.0,
        }

    def test_literal_fine_control_is_unique_actionable_and_returns_named_evidence(self):
        output = "JIAN_YING_FINE_OPTION_PRESSED\tAXRadioButton\t精细\t\t0"
        with patch.object(ui, "_as", return_value=(output, "")) as run:
            receipt = ui._press_exactly_one_literal_fine_option()

        self.assertEqual(receipt["literal"], "精细")
        self.assertEqual(receipt["role"], "AXRadioButton")
        self.assertEqual(receipt["name"], "精细")
        script = run.call_args.args[0]
        self.assertIn('vfRole is not "AXStaticText"', script)
        self.assertIn('vfActionNames contains "AXPress"', script)
        self.assertIn('(count of vfMatches) is not 1', script)
        self.assertIn('perform action "AXPress" of vfFine', script)
        self.assertNotIn("click at", script)

    def test_literal_fine_control_missing_or_ambiguous_fails_closed_without_retry(self):
        with patch.object(
            ui, "_as", return_value=("", "JIAN_YING_FINE_OPTION_CONTROL_MISSING_OR_AMBIGUOUS count=2")
        ) as run:
            with self.assertRaisesRegex(RuntimeError, "FINE_OPTION_PRESS_FAILED"):
                ui._press_exactly_one_literal_fine_option()
        self.assertEqual(run.call_count, 1)

    def test_selected_fine_readback_must_be_fresh_actionable_and_selected(self):
        output = "JIAN_YING_FINE_MODE_SELECTED\tAXRadioButton\t精细\t\t0\ttrue\tAXPress, AXShowMenu"
        with patch.object(ui, "_as", return_value=(output, "")) as run:
            receipt = ui._read_selected_fine_option()

        self.assertEqual(receipt["literal"], "精细")
        self.assertEqual(receipt["selected"], "true")
        self.assertIn("AXPress", receipt["actions"])
        script = run.call_args.args[0]
        self.assertIn('attribute "AXSelected"', script)
        self.assertIn('vfRole is not "AXStaticText"', script)
        self.assertIn('vfActionNames contains "AXPress"', script)
        self.assertIn('(count of vfMatches) is not 1', script)

    def test_selected_fine_readback_rejects_unselected_or_non_actionable_state(self):
        not_selected = "JIAN_YING_FINE_MODE_SELECTED\tAXRadioButton\t精细\t\t0\t0\tAXPress"
        with patch.object(ui, "_as", return_value=(not_selected, "")):
            with self.assertRaisesRegex(RuntimeError, "READBACK_NOT_SELECTED"):
                ui._read_selected_fine_option()

        non_actionable = "JIAN_YING_FINE_MODE_SELECTED\tAXRadioButton\t精细\t\t1\ttrue\tAXShowMenu"
        with patch.object(ui, "_as", return_value=(non_actionable, "")):
            with self.assertRaisesRegex(RuntimeError, "READBACK_NOT_ACTIONABLE"):
                ui._read_selected_fine_option()

    def test_verified_fine_activation_requires_all_named_steps_and_returns_readback(self):
        option = {"literal": "精细", "role": "AXRadioButton", "name": "精细", "description": "", "value_before_press": "0"}
        selected = {"literal": "精细", "role": "AXRadioButton", "name": "精细", "description": "", "value": "1", "selected": "true", "actions": "AXPress"}
        with patch.object(ui, "_press_exactly_one_ax_description") as named_press, \
             patch.object(ui, "_press_exactly_one_literal_fine_option", return_value=option) as literal_press, \
             patch.object(ui, "_read_selected_fine_option", return_value=selected) as readback, \
             patch.object(ui.time, "sleep"):
            receipt = ui._activate_verified_fine_matting()

        self.assertEqual(
            named_press.call_args_list,
            [
                unittest.mock.call(ui._MATTING_KEYING_TAB_DESCRIPTION),
                unittest.mock.call(ui._INTELLIGENT_MATTING_CONTROL_DESCRIPTION),
            ],
        )
        literal_press.assert_called_once_with()
        readback.assert_called_once_with()
        self.assertEqual(receipt["fine_option_selected"], selected)

    def test_fine_readback_failure_never_records_matting_start_timestamp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.mp4"
            payload = b"source bytes"
            source.write_bytes(payload)
            digest = hashlib.sha256(payload).hexdigest()
            copy = root / f"vf_import_job_123_{digest[:12]}.mp4"
            copy.write_bytes(payload)
            draft = root / "draft"
            draft.mkdir()
            direct_receipt = {
                "timeline_id": "direct-open-timeline",
                "source_label": copy.name,
                "direct_open_event": True,
            }
            progress = []
            with patch.object(ui, "CANONICAL_IMPORT_DIR", root), \
                 patch.object(ui, "_source_video_info", return_value=self._source_info()), \
                 patch.object(ui, "_activate"), \
                 patch.object(ui, "_make_import_copy", return_value=(copy, digest)), \
                 patch.object(ui, "_active_draft_root", return_value=draft), \
                 patch.object(ui, "_draft_timeline_snapshot", return_value={"timeline_ids": frozenset(), "active_id": "", "names": {}}), \
                 patch.object(ui, "_direct_open_media_tile_already_present", return_value=False), \
                 patch.object(ui.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                 patch.object(ui, "_wait_open_event_timeline_created", return_value=direct_receipt), \
                 patch.object(ui, "_elem_count", return_value=1), \
                 patch.object(ui, "_snapshot_matting_tree", return_value={}), \
                 patch.object(ui, "_matting_ui_snapshot", return_value={"complete_markers": [], "controls": []}), \
                 patch.object(ui, "_activate_verified_fine_matting", side_effect=RuntimeError("JIAN_YING_FINE_MODE_READBACK_NOT_SELECTED")), \
                 patch.object(ui.time, "monotonic") as monotonic, \
                 patch.object(ui.time, "time_ns", return_value=123) as time_ns:
                with self.assertRaisesRegex(RuntimeError, "FINE_MODE_READBACK_NOT_SELECTED"):
                    ui._trigger_fine_matting(
                        source, job_id="job_123", ffprobe="ffprobe",
                        progress_cb=lambda *args: progress.append(args),
                    )

        # Direct-open evidence does not write a timeline-action timestamp;
        # failed Fine readback occurs before either matting-start clock.
        self.assertEqual(time_ns.call_count, 0)
        monotonic.assert_not_called()
        self.assertNotIn((25, 0), progress)

    def test_successful_trigger_records_exact_fine_readback_only_after_selection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.mp4"
            payload = b"source bytes"
            source.write_bytes(payload)
            digest = hashlib.sha256(payload).hexdigest()
            copy = root / f"vf_import_job_456_{digest[:12]}.mp4"
            copy.write_bytes(payload)
            draft = root / "draft"
            draft.mkdir()
            direct_receipt = {
                "timeline_id": "direct-open-timeline",
                "source_label": copy.name,
                "direct_open_event": True,
            }
            fine_readback = {
                "keying_tab_control": ui._MATTING_KEYING_TAB_DESCRIPTION,
                "intelligent_matting_control": ui._INTELLIGENT_MATTING_CONTROL_DESCRIPTION,
                "fine_option_press": {"literal": "精细", "role": "AXRadioButton", "name": "精细", "description": "", "value_before_press": "0"},
                "fine_option_selected": {"literal": "精细", "role": "AXRadioButton", "name": "精细", "description": "", "value": "1", "selected": "true", "actions": "AXPress"},
            }
            with patch.object(ui, "CANONICAL_IMPORT_DIR", root), \
                 patch.object(ui, "_source_video_info", return_value=self._source_info()), \
                 patch.object(ui, "_activate"), \
                 patch.object(ui, "_make_import_copy", return_value=(copy, digest)), \
                 patch.object(ui, "_active_draft_root", return_value=draft), \
                 patch.object(ui, "_draft_timeline_snapshot", return_value={"timeline_ids": frozenset(), "active_id": "", "names": {}}), \
                 patch.object(ui, "_direct_open_media_tile_already_present", return_value=False), \
                 patch.object(ui.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                 patch.object(ui, "_wait_open_event_timeline_created", return_value=direct_receipt), \
                 patch.object(ui, "_elem_count", return_value=1), \
                 patch.object(ui, "_snapshot_matting_tree", return_value={}), \
                 patch.object(ui, "_matting_ui_snapshot", return_value={"complete_markers": [], "controls": []}), \
                 patch.object(ui, "_activate_verified_fine_matting", return_value=fine_readback) as activate_fine, \
                 patch.object(ui.time, "monotonic", return_value=42.5), \
                 patch.object(ui.time, "time_ns", side_effect=[100, 200]):
                receipt = ui._trigger_fine_matting(source, job_id="job_456", ffprobe="ffprobe")

        activate_fine.assert_called_once_with()
        self.assertEqual(receipt["fine_matting_ax_readback"], fine_readback)
        self.assertEqual(receipt["_matting_started_monotonic"], 42.5)
        self.assertEqual(receipt["_matting_started_ns"], 100)

    def test_direct_open_rejects_a_draft_change_before_receipt_can_be_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.mp4"
            payload = b"source bytes"
            source.write_bytes(payload)
            digest = hashlib.sha256(payload).hexdigest()
            copy = root / f"vf_import_job_direct_{digest[:12]}.mp4"
            copy.write_bytes(payload)
            draft_before = root / "draft-before"
            draft_after = root / "draft-after"
            draft_before.mkdir()
            draft_after.mkdir()
            with patch.object(ui, "CANONICAL_IMPORT_DIR", root), \
                 patch.object(ui, "_source_video_info", return_value=self._source_info()), \
                 patch.object(ui, "_activate"), \
                 patch.object(ui, "_make_import_copy", return_value=(copy, digest)), \
                 patch.object(ui, "_active_draft_root", side_effect=[draft_before, draft_after]), \
                 patch.object(ui, "_draft_timeline_snapshot", return_value={"timeline_ids": frozenset(), "active_id": "", "names": {}}), \
                 patch.object(ui, "_direct_open_media_tile_already_present", return_value=False), \
                 patch.object(ui.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                 patch.object(ui, "_wait_open_event_timeline_created") as direct_receipt:
                with self.assertRaisesRegex(RuntimeError, "ACTIVE_DRAFT_CHANGED_DURING_OPEN"):
                    ui._trigger_fine_matting(source, job_id="job_direct", ffprobe="ffprobe")

        direct_receipt.assert_not_called()

    def test_failed_fine_trigger_cannot_continue_to_deadline_or_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.mp4"
            source.write_bytes(b"source")
            output = root / "output.mov"
            with patch.object(ui, "_wait_for_rpa_foreground_quiet"), \
                 patch.object(ui, "_jianying_ui_responsive", return_value=True), \
                 patch.object(ui, "_relaunch_jianying_clean_home"), \
                 patch.object(ui, "_activate"), \
                 patch.object(ui, "_trigger_fine_matting", side_effect=RuntimeError("JIAN_YING_FINE_MODE_READBACK_NOT_SELECTED")), \
                 patch.object(ui, "_wait_for_export_deadline") as wait_for_deadline, \
                 patch.object(ui, "_export_mov") as export:
                with self.assertRaisesRegex(RuntimeError, "FINE_MODE_READBACK_NOT_SELECTED"):
                    ui._run_jianying_fine_ui_locked(source, output)
        wait_for_deadline.assert_not_called()
        export.assert_not_called()

    def test_production_timeline_and_fine_trigger_have_no_coordinate_or_static_fallbacks(self):
        for retired in (
            "_source_clip_query",
            "_wait_source_timeline_clip",
            "_wait_open_event_source_timeline",
            "_exact_source_timeline_already_present",
            "_import_copy_via_named_panel",
            "_ensure_source_media_tile",
            "_add_source_to_timeline",
            "_wait_source_timeline_created",
        ):
            self.assertFalse(hasattr(ui, retired), retired)
        trigger_source = inspect.getsource(ui._trigger_fine_matting)
        for token in (
            "_elem_pos(",
            "_swift_right_click(",
            "_perform(",
            "_set_media_bin_search(",
            "_exact_source_timeline_already_present(",
            "_wait_open_event_source_timeline(",
            "_ensure_source_media_tile(",
            "_add_source_to_timeline(",
        ):
            self.assertNotIn(token, trigger_source)


class JianyingMattingCompletionTests(unittest.TestCase):
    def test_production_export_delay_is_ten_minutes(self):
        self.assertEqual(ui.FINE_MATTING_EXPORT_DELAY_SECONDS, 600)

    def test_export_deadline_is_measured_from_fine_matting_start(self):
        class FakeClock:
            current = 100.0

            @classmethod
            def monotonic(cls):
                return cls.current

            @classmethod
            def sleep(cls, seconds):
                cls.current += seconds

        progress = []
        with patch.object(ui, "time", FakeClock):
            elapsed = ui._wait_for_export_deadline(
                100.0, delay_seconds=3.0,
                progress_cb=lambda percent, frames: progress.append((percent, frames)),
            )

        self.assertEqual(elapsed, 3.0)
        self.assertTrue(progress)
        self.assertEqual(progress[-1][1], 0)

    def test_export_apply_confirm_controls_alone_are_not_completion(self):
        before = {
            "complete_markers": [],
            "controls": ["automationaiMattingExport", "automationaiMattingApply"],
        }
        after = {
            "complete_markers": [],
            "controls": ["automationaiMattingExport", "automationaiMattingApply"],
        }
        self.assertFalse(ui._matting_completion_detected(before, after))

    def test_explicit_completion_marker_appearing_after_trigger_is_completion(self):
        before = {"complete_markers": [], "controls": ["automationrangeItem"]}
        after = {
            "complete_markers": ["automationaiMattingComplete"],
            "controls": ["automationaiMattingExport"],
        }
        self.assertTrue(ui._matting_completion_detected(before, after))

    def test_active_draft_requires_one_lock_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = root / "isolated draft"
            second = root / "unlocked draft"
            first.mkdir()
            second.mkdir()
            (first / ".locked").touch()
            self.assertEqual(ui._active_draft_root(root), first.resolve())
            (second / ".locked").touch()
            with self.assertRaisesRegex(RuntimeError, "ACTIVE_DRAFT_AMBIGUOUS"):
                ui._active_draft_root(root)

    def test_matting_completion_requires_new_full_mask_set_and_stable_video(self):
        with tempfile.TemporaryDirectory() as tmp:
            draft = Path(tmp) / "isolated draft"
            mask_dir = draft / "matting" / "clip-1" / "2" / "maskinfo"
            mask_dir.mkdir(parents=True)
            video = mask_dir.parent / "matte_0_1000000.mp4"
            source_copy = mask_dir.parent / "matte_0_1000000_temp.mp4"
            video.write_bytes(b"verified matte result")
            source_copy.write_bytes(b"source video")
            for index in range(10):
                (mask_dir / str(index * 100000)).write_bytes(b"mask")
            pixel_masks, mocf_path = _write_valid_pixel_masks(mask_dir.parent)

            source = {"duration": 1.0, "fps": 10.0, "frames": 10, "width": 720, "height": 1280}
            source_sha256 = ui._sha256_file(source_copy)
            baseline = {}
            started_ns = min(video.stat().st_mtime_ns, next(mask_dir.iterdir()).stat().st_mtime_ns) - 1
            observed = {
                "codec": "hevc", "duration": 1.0, "frames": 10, "fps": 30.0,
                "width": 720, "height": 1280, "bytes": video.stat().st_size,
            }
            with patch.object(ui, "_probe_video", return_value=observed) as probe, \
                 patch.object(ui.time, "sleep"):
                receipt = ui._wait_for_matting_artifacts(
                    draft, baseline, source_info=source, source_sha256=source_sha256, ffprobe="ffprobe",
                    started_ns=started_ns, poll=0, tries=3,
                )

            self.assertEqual(receipt["completion_source"], "draft_matting_video_and_fresh_aligned_pixel_masks")
            self.assertEqual(receipt["maskinfo_files"], 10)
            self.assertFalse(receipt["maskinfo_pixel_alpha"])
            self.assertEqual(receipt["maskinfo_aligned_frames"], 10)
            self.assertEqual(receipt["pixel_mask_files"], 10)
            self.assertEqual(receipt["pixel_mask_evidence"]["mask_frames"], 10)
            self.assertEqual(receipt["pixel_mask_evidence"]["mask_width"], 256)
            self.assertEqual(receipt["pixel_mask_evidence"]["mask_height"], 448)
            self.assertEqual(receipt["result_media"]["frames"], 10)
            self.assertEqual(receipt["source_copy_sha256"], source_sha256)
            self.assertEqual(probe.call_count, 1)

    def test_stale_artifacts_and_incomplete_mask_set_do_not_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            draft = Path(tmp) / "isolated draft"
            mask_dir = draft / "matting" / "clip-1" / "2" / "maskinfo"
            mask_dir.mkdir(parents=True)
            video = mask_dir.parent / "matte_0_1000000.mp4"
            source_copy = mask_dir.parent / "matte_0_1000000_temp.mp4"
            video.write_bytes(b"old result")
            source_copy.write_bytes(b"source video")
            for index in range(8):
                (mask_dir / str(index * 100000)).write_bytes(b"mask")
            source = {"duration": 1.0, "fps": 10.0, "frames": 10, "width": 720, "height": 1280}
            source_sha256 = ui._sha256_file(source_copy)
            baseline = ui._snapshot_matting_tree(draft)
            with patch.object(ui.time, "sleep"):
                with self.assertRaisesRegex(TimeoutError, "ARTIFACTS_UNVERIFIED"):
                    ui._wait_for_matting_artifacts(
                        draft, baseline, source_info=source, source_sha256=source_sha256, ffprobe="ffprobe",
                        started_ns=0, poll=0, tries=1,
                    )

            # A new result without enough fresh per-frame masks is still incomplete.
            video.write_bytes(b"new result bytes")
            (mask_dir / "800000").write_bytes(b"mask")
            baseline = ui._snapshot_matting_tree(draft)
            video.write_bytes(b"newer result bytes")
            with patch.object(ui.time, "sleep"):
                with self.assertRaisesRegex(TimeoutError, "ARTIFACTS_UNVERIFIED"):
                    ui._wait_for_matting_artifacts(
                        draft, baseline, source_info=source, source_sha256=source_sha256, ffprobe="ffprobe",
                        started_ns=0, poll=0, tries=1,
                    )

    def test_result_duration_or_dimensions_mismatch_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            draft = Path(tmp) / "isolated draft"
            mask_dir = draft / "matting" / "clip-1" / "2" / "maskinfo"
            mask_dir.mkdir(parents=True)
            video = mask_dir.parent / "matte_0_1000000.mp4"
            source_copy = mask_dir.parent / "matte_0_1000000_temp.mp4"
            video.write_bytes(b"verified matte result")
            source_copy.write_bytes(b"source video")
            for index in range(10):
                (mask_dir / str(index * 100000)).write_bytes(b"mask")
            _write_valid_pixel_masks(mask_dir.parent)
            source = {"duration": 1.0, "fps": 10.0, "frames": 10, "width": 720, "height": 1280}
            source_sha256 = ui._sha256_file(source_copy)
            with patch.object(ui, "_probe_video", return_value={
                "codec": "hevc", "duration": 8.0, "frames": 10, "fps": 30.0,
                "width": 720, "height": 1280, "bytes": video.stat().st_size,
            }), patch.object(ui.time, "sleep"):
                with self.assertRaisesRegex(RuntimeError, "DURATION_MISMATCH"):
                    ui._wait_for_matting_artifacts(
                        draft, {}, source_info=source, source_sha256=source_sha256, ffprobe="ffprobe",
                        started_ns=0, poll=0, tries=3,
                    )


class JianyingExportEvidenceTests(unittest.TestCase):
    def test_current_export_ax_shape_fails_closed_when_profile_controls_are_absent(self):
        # The installed UI exposes the path, a settings group and the buttons,
        # but not the profile controls. It must not export the observed 4K/30fps
        # defaults or claim that the UHD switch was enabled.
        controls = [
            {"role": "text", "name": "", "description": "ExportFileNameInput",
             "value": "/Users/test/Movies/draft.mov"},
            {"role": "text", "name": "", "description": "automationvideoPanelSettingsGroup", "value": ""},
            {"role": "checkbox", "name": "automationbackupCheckBox",
             "description": "automationbackupCheckBox", "value": "0"},
            {"role": "button", "name": "automationcancel", "description": "automationcancel", "value": ""},
            {"role": "button", "name": "ExportOkBtn", "description": "ExportOkBtn", "value": ""},
        ]
        with patch.object(ui, "_export_dialog_controls", return_value=controls):
            with self.assertRaisesRegex(RuntimeError, "SETTING_CONTROL_UNAVAILABLE: ultra_clear"):
                ui._set_export_profile("导出-draft")

    def test_export_does_not_press_export_button_when_profile_is_unavailable(self):
        controls = [
            {"role": "text", "name": "", "description": "ExportFileNameInput",
             "value": "/Users/test/Movies/draft.mov"},
            {"role": "text", "name": "", "description": "automationvideoPanelSettingsGroup", "value": ""},
            {"role": "button", "name": "ExportOkBtn", "description": "ExportOkBtn", "value": ""},
        ]
        with patch.object(ui, "_activate"), patch.object(ui, "_current_draft_title", return_value="draft"), \
             patch.object(ui, "_swift_ax_query", return_value=[]), \
             patch.object(ui, "_as", side_effect=[("", ""), ("导出-draft", "")]), \
             patch.object(ui, "_export_dialog_controls", return_value=controls), \
             patch.object(ui, "_press_export_ax_control") as press, patch.object(ui.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "SETTING_CONTROL_UNAVAILABLE: ultra_clear"):
                ui._export_mov("source", source_duration=1.0, source_width=720, source_height=1280)
        press.assert_not_called()

    def test_export_profile_sets_and_verifies_named_controls(self):
        initial = [
            {"role": "checkbox", "name": "", "description": "一键超清", "value": "0"},
            {"role": "pop up button", "name": "", "description": "分辨率", "value": "4K"},
            {"role": "pop up button", "name": "", "description": "帧率", "value": "30"},
        ]
        after_ultra = [dict(initial[0], value="1"), initial[1], initial[2]]
        after_resolution = [dict(after_ultra[0]), dict(initial[1], value="1080P"), initial[2]]
        after_fps = [dict(after_ultra[0]), dict(initial[1], value="1080P"), dict(initial[2], value="60 fps")]
        with patch.object(ui, "_export_dialog_controls", side_effect=[initial, after_ultra, after_resolution, after_fps]), \
             patch.object(ui, "_press_export_ax_control") as press, \
             patch.object(ui, "_set_export_ax_value") as set_value:
            evidence = ui._set_export_profile("导出-draft")

        self.assertTrue(evidence["ultra_clear"])
        self.assertEqual(evidence["resolution"], "1080P")
        self.assertEqual(evidence["frame_rate"], "60 fps")
        self.assertEqual(press.call_count, 1)
        self.assertEqual([call.args[2] for call in set_value.call_args_list], ["1080P", "60"])


class JianyingMaskAlignmentTests(unittest.TestCase):
    def test_exact_per_frame_maskinfo_timestamps_cover_source(self):
        timestamps = [round(index / 10 * 1_000_000) for index in range(10)]
        self.assertTrue(ui._maskinfo_timestamps_cover_frames(timestamps, frame_count=10, fps=10))

    def test_missing_maskinfo_frame_does_not_cover_source(self):
        timestamps = [round(index / 10 * 1_000_000) for index in range(10) if index != 4]
        self.assertFalse(ui._maskinfo_timestamps_cover_frames(timestamps, frame_count=10, fps=10))

    def test_misaligned_interior_maskinfo_is_not_counted_as_a_frame(self):
        # Same start/end and record count, but frame 4 was replaced by a record
        # halfway between source frame times. It is not reliable per-frame proof.
        timestamps = [0, 100_000, 200_000, 300_000, 350_000, 500_000, 600_000, 700_000, 800_000, 900_000]
        self.assertFalse(ui._maskinfo_timestamps_cover_frames(timestamps, frame_count=10, fps=10))

    def test_pixel_masks_require_one_exactly_aligned_file_per_frame(self):
        timestamps = [round(index / 30 * 1_000_000) for index in range(12)]
        self.assertTrue(ui._pixel_mask_timestamps_cover_frames(timestamps, frame_count=12, fps=30))
        self.assertFalse(ui._pixel_mask_timestamps_cover_frames(timestamps[:-1], frame_count=12, fps=30))
        duplicate = timestamps[:-1] + [timestamps[-2]]
        self.assertFalse(ui._pixel_mask_timestamps_cover_frames(duplicate, frame_count=12, fps=30))
        misaligned = list(timestamps)
        misaligned[5] += 12_000
        self.assertFalse(ui._pixel_mask_timestamps_cover_frames(misaligned, frame_count=12, fps=30))

    def test_bounding_box_only_jianying_maskinfo_is_not_pixel_alpha(self):
        # Observed Jianying schema: a normalized bounding box, no per-pixel data.
        observed = {"boundingBox": {"left": 0.23, "top": 0.16, "right": 1, "bottom": 1, "width": 256, "height": 448}}
        self.assertNotIn("alpha", observed)
        self.assertNotIn("mask", observed)
        self.assertFalse(ui._pixel_format_has_alpha("yuv420p"))

    def test_candidate_rejects_missing_mask_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            draft = Path(tmp) / "draft"
            video_dir = draft / "matting" / "clip-1" / "2"
            video_dir.mkdir(parents=True)
            video = video_dir / "matte_0_1000000.mp4"
            source_copy = video_dir / "matte_0_1000000_temp.mp4"
            video.write_bytes(b"matte")
            source_copy.write_bytes(b"source")
            self.assertIsNone(ui._changed_matting_candidate(
                draft, {}, started_ns=0,
                source_info={"duration": 1.0, "fps": 10.0, "frames": 10, "width": 4, "height": 4},
            ))

    def test_candidate_rejects_same_count_but_misaligned_maskinfo(self):
        with tempfile.TemporaryDirectory() as tmp:
            draft = Path(tmp) / "draft"
            mask_dir = draft / "matting" / "clip-1" / "2" / "maskinfo"
            mask_dir.mkdir(parents=True)
            video = mask_dir.parent / "matte_0_1000000.mp4"
            source_copy = mask_dir.parent / "matte_0_1000000_temp.mp4"
            video.write_bytes(b"matte")
            source_copy.write_bytes(b"source")
            timestamps = [0, 100_000, 200_000, 300_000, 350_000, 500_000, 600_000, 700_000, 800_000, 900_000]
            for timestamp in timestamps:
                (mask_dir / str(timestamp)).write_text('{"boundingBox":{}}')
            self.assertIsNone(ui._changed_matting_candidate(
                draft, {}, started_ns=0,
                source_info={"duration": 1.0, "fps": 10.0, "frames": 10, "width": 4, "height": 4},
            ))

    def test_candidate_rejects_stale_pixel_masks_even_if_timestamps_are_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            draft = Path(tmp) / "draft"
            maskinfo = draft / "matting" / "clip-1" / "2" / "maskinfo"
            maskinfo.mkdir(parents=True)
            video_dir = maskinfo.parent
            video = video_dir / "matte_0_1000000.mp4"
            source_copy = video_dir / "matte_0_1000000_temp.mp4"
            video.write_bytes(b"matte")
            source_copy.write_bytes(b"source")
            for timestamp in range(0, 1_000_000, 100_000):
                (maskinfo / str(timestamp)).write_text('{"boundingBox":{}}')
            _write_valid_pixel_masks(video_dir)
            baseline = ui._snapshot_matting_tree(draft)
            self.assertIsNone(ui._changed_matting_candidate(
                draft, baseline, started_ns=0,
                source_info={"duration": 1.0, "fps": 10.0, "frames": 10, "width": 4, "height": 4},
            ))


class JianyingPixelMaskValidationTests(unittest.TestCase):
    def test_full_fresh_mask_sequence_is_hash_and_mocf_bound(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            masks, mocf_path = _write_valid_pixel_masks(root, frame_count=3, fps=30)
            source_copy = root / "source.mp4"
            source_copy.write_bytes(b"source bytes")
            digest = ui._sha256_file(source_copy)
            evidence = ui._validate_pixel_mask_sequence(
                masks, source_info={"frames": 3, "fps": 30.0},
                source_copy=source_copy, source_sha256=digest, mocf_path=mocf_path,
            )
            self.assertEqual(evidence["mask_frames"], 3)
            self.assertEqual(evidence["mask_width"], 256)
            self.assertEqual(evidence["mask_height"], 448)
            self.assertEqual(evidence["source_sha256"], digest)
            self.assertEqual(len(evidence["mask_sha256"]), 64)
            self.assertAlmostEqual(evidence["mean_foreground_coverage"], 0.5, places=3)
            self.assertEqual(evidence["transparent_frames"], 0)
            self.assertEqual(evidence["opaque_frames"], 0)

    def test_missing_or_duplicate_pixel_mask_frame_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            masks, mocf_path = _write_valid_pixel_masks(root, frame_count=3, fps=30)
            source_copy = root / "source.mp4"
            source_copy.write_bytes(b"source bytes")
            digest = ui._sha256_file(source_copy)
            kwargs = dict(source_info={"frames": 3, "fps": 30.0}, source_copy=source_copy,
                          source_sha256=digest, mocf_path=mocf_path)
            with self.assertRaisesRegex(RuntimeError, "FRAME_COUNT_MISMATCH"):
                ui._validate_pixel_mask_sequence(masks[:-1], **kwargs)
            with self.assertRaisesRegex(RuntimeError, "TIMESTAMPS_MISMATCH"):
                ui._validate_pixel_mask_sequence([masks[0], masks[0], masks[2]], **kwargs)

    def test_source_hash_shape_and_mocf_mismatches_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            masks, mocf_path = _write_valid_pixel_masks(root, frame_count=3, fps=30)
            source_copy = root / "source.mp4"
            source_copy.write_bytes(b"source bytes")
            digest = ui._sha256_file(source_copy)
            kwargs = dict(source_info={"frames": 3, "fps": 30.0}, source_copy=source_copy,
                          source_sha256=digest, mocf_path=mocf_path)
            with self.assertRaisesRegex(RuntimeError, "SOURCE_HASH_MISMATCH"):
                ui._validate_pixel_mask_sequence(masks, **{**kwargs, "source_sha256": "0" * 64})
            masks[0].write_bytes(b"bad")
            with self.assertRaisesRegex(RuntimeError, "SHAPE_INVALID"):
                ui._validate_pixel_mask_sequence(masks, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            masks, mocf_path = _write_valid_pixel_masks(root, frame_count=3, fps=30)
            source_copy = root / "source.mp4"
            source_copy.write_bytes(b"source bytes")
            payload = __import__("json").loads(mocf_path.read_text())
            payload["data"] = "0,33333,99999"
            mocf_path.write_text(__import__("json").dumps(payload))
            with self.assertRaisesRegex(RuntimeError, "MOCF_TIMESTAMP_MISMATCH"):
                ui._validate_pixel_mask_sequence(
                    masks, source_info={"frames": 3, "fps": 30.0}, source_copy=source_copy,
                    source_sha256=ui._sha256_file(source_copy), mocf_path=mocf_path,
                )


class JianyingAlphaIntegrityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        runtime = Path(__file__).resolve().parents[1] / "build" / "runtime"
        cls.ffmpeg = runtime / "ffmpeg"
        cls.ffprobe = runtime / "ffprobe"
        if not cls.ffmpeg.is_file() or not cls.ffprobe.is_file():
            raise unittest.SkipTest("bundled build/runtime ffmpeg/ffprobe are required for the alpha round-trip regression")

    def _write_opaque_black_mov(self, root: Path) -> Path:
        raw = root / "opaque-black.rgb"
        raw.write_bytes(bytes(64 * 64 * 3) * 3)
        mov = root / "opaque-black.mov"
        encoded = subprocess.run(
            [str(self.ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin",
             "-f", "rawvideo", "-pixel_format", "rgb24", "-video_size", "64x64",
             "-framerate", "2", "-i", str(raw), "-frames:v", "3", "-an",
             "-c:v", "qtrle", "-pix_fmt", "rgb24", "-y", str(mov)],
            capture_output=True,
        )
        if encoded.returncode != 0:
            self.skipTest("bundled ffmpeg build does not provide a tiny opaque qtrle fixture")
        return mov

    def _write_full_black_subject_masks(self, root: Path, *, frame_count: int = 3, fps: int = 2):
        mask_dir = root / "mask"
        mask_dir.mkdir()
        masks = []
        timestamps = []
        for index in range(frame_count):
            timestamp = round(index / fps * 1_000_000)
            timestamps.append(timestamp)
            values = bytearray()
            for _y in range(ui._PIXEL_MASK_HEIGHT):
                for x in range(ui._PIXEL_MASK_WIDTH):
                    if x < 96:
                        value = 0
                    elif x >= 160:
                        value = 255
                    else:
                        value = round((x - 96) * 255 / (160 - 97))
                    values.append(value)
            path = mask_dir / str(timestamp)
            path.write_bytes(values)
            masks.append(path)
        mocf = root / "mocf"
        mocf.write_text(json.dumps({"desc": {"num": frame_count},
            "data": ",".join(map(str, timestamps))}), encoding="utf-8")
        return masks, mocf

    def _write_rgba_fixture(self, root: Path) -> Path:
        # Both regions are RGB black. Only the real alpha plane distinguishes the
        # transparent background (left) from black subject pixels/clothing (right).
        raw = root / "black-subject.rgba"
        frame = bytearray()
        for _y in range(64):
            for x in range(64):
                frame.extend((0, 0, 0, 0 if x < 32 else 255))
        raw.write_bytes(bytes(frame) * 3)
        mov = root / "black-subject.mov"
        encoded = subprocess.run(
            [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
             "-f", "rawvideo", "-pixel_format", "rgba", "-video_size", "64x64",
             "-framerate", "2", "-i", str(raw), "-frames:v", "3", "-an",
             "-c:v", "qtrle", "-pix_fmt", "argb", str(mov)],
            capture_output=True,
        )
        if encoded.returncode != 0:
            self.skipTest("ffmpeg build does not provide a tiny alpha-capable qtrle encoder")
        return mov

    def test_prores4444_round_trip_preserves_black_subject_pixels_from_fresh_masks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mov = self._write_opaque_black_mov(root)
            source_copy = root / "source-copy.mp4"
            source_copy.write_bytes(mov.read_bytes())
            source_hash = ui._sha256_file(source_copy)
            masks, mocf = self._write_full_black_subject_masks(root)
            output = root / "out.mov"
            receipt = ui._mov_to_prores4444(
                mov, output, ffmpeg=self.ffmpeg, ffprobe=self.ffprobe,
                pixel_masks=masks, mask_source_copy=source_copy,
                mask_source_sha256=source_hash,
                mask_source_info={"frames": 3, "fps": 2.0}, mask_mocf_path=mocf,
            )
            self.assertTrue(receipt["alpha_verified"])
            self.assertEqual(receipt["alpha_source"], "jianying_pixel_mask")
            self.assertEqual(receipt["output_container"], "QuickTime MOV")
            self.assertEqual(receipt["output_extension"], ".mov")
            self.assertEqual(receipt["output_codec"].split(" ")[2], "4444")
            self.assertEqual(receipt["pixel_mask_evidence"]["source_sha256"], source_hash)
            self.assertEqual(receipt["pixel_mask_evidence"]["mask_frames"], 3)
            alpha = ui._sample_alpha_plane(output, str(self.ffmpeg), timestamp=0, width=64, height=64)
            self.assertLessEqual(alpha[0], 8, "black background should remain transparent")
            self.assertGreaterEqual(alpha[63], 247, "black subject pixel must remain opaque")
            self.assertEqual(receipt["frames"], 3)
            self.assertAlmostEqual(receipt["fps"], 2.0)

    def test_opaque_black_mov_is_rejected_without_creating_prores_alpha_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mov = self._write_opaque_black_mov(root)
            output = root / "out.mov"
            with self.assertRaisesRegex(RuntimeError, "ALPHA_PLANE_MISSING"):
                ui._mov_to_prores4444(mov, output, ffmpeg=self.ffmpeg, ffprobe=self.ffprobe)
            self.assertFalse(output.exists())

    def test_export_button_is_selected_by_exact_ax_name_only(self):
        controls = [
            {"role": "button", "name": "automationcancel", "description": "automationcancel", "value": ""},
            {"role": "button", "name": "ExportOkBtn", "description": "ExportOkBtn", "value": ""},
        ]
        self.assertEqual(ui._find_export_button(controls)["name"], "ExportOkBtn")
        with self.assertRaisesRegex(RuntimeError, "CONFIRM_BUTTON_MISSING_OR_AMBIGUOUS"):
            ui._find_export_button(controls[:1])

    def test_export_destination_comes_from_filename_field_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            selected = root / "draft.mov"
            selected.write_bytes(b"existing")
            field = {"role": "text", "name": "", "description": "ExportFileNameInput", "value": str(selected)}
            rewritten = dict(field, value=str(root / "draft_job-123.mov"))
            with patch.object(ui, "_read_export_control", side_effect=[field, rewritten]) as read, \
                 patch.object(ui, "_set_export_ax_value") as set_value:
                target = ui._resolve_export_target("导出-draft", "job-123")

            self.assertEqual(target, root / "draft_job-123.mov")
            set_value.assert_called_once_with("导出-draft", field, str(target))
            self.assertEqual(selected.read_bytes(), b"existing")
            self.assertEqual(read.call_count, 2)

    def test_export_destination_rejects_path_not_selected_by_jianying(self):
        with patch.object(ui, "_read_export_control", return_value={
            "role": "text", "name": "", "description": "ExportFileNameInput", "value": "relative.mov",
        }):
            with self.assertRaisesRegex(RuntimeError, "DESTINATION_INVALID"):
                ui._resolve_export_target("导出-draft", "job-123")

    def test_exported_mov_must_match_size_rate_and_source_duration(self):
        good = {"width": 1080, "height": 1920, "fps": 60.0, "duration": 1.0,
                "bytes": 1234, "codec": "hevc"}
        with tempfile.TemporaryDirectory() as tmp:
            mov = Path(tmp) / "export.mov"
            mov.write_bytes(b"mov")
            with patch.object(ui, "_probe_video", return_value=good):
                receipt = ui._validate_exported_mov(
                    mov, ffprobe="ffprobe", source_duration=1.0, source_width=720, source_height=1280
                )
            self.assertEqual(receipt["verified_profile"], "1080x1920@60fps")
            self.assertEqual(receipt["duration_delta"], 0)
            for field, value, expected_error in (
                ("width", 3840, "RESOLUTION_MISMATCH"),
                ("fps", 30.0, "FRAME_RATE_MISMATCH"),
                ("duration", 8.0, "DURATION_MISMATCH"),
            ):
                with self.subTest(field=field), patch.object(ui, "_probe_video", return_value=good | {field: value}):
                    with self.assertRaisesRegex(RuntimeError, expected_error):
                        ui._validate_exported_mov(
                            mov, ffprobe="ffprobe", source_duration=1.0,
                            source_width=720, source_height=1280,
                        )

    def test_export_validation_preserves_landscape_orientation_at_1080p(self):
        landscape = {"width": 1920, "height": 1080, "fps": 60.0, "duration": 1.0,
                     "bytes": 1234, "codec": "hevc"}
        with tempfile.TemporaryDirectory() as tmp:
            mov = Path(tmp) / "landscape.mov"
            mov.write_bytes(b"mov")
            with patch.object(ui, "_probe_video", return_value=landscape):
                receipt = ui._validate_exported_mov(
                    mov, ffprobe="ffprobe", source_duration=1.0,
                    source_width=1280, source_height=720,
                )
        self.assertEqual(receipt["verified_profile"], "1920x1080@60fps")

    def test_export_file_waits_for_exact_fresh_stable_destination(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "selected.mov"
            started_ns = time.time_ns() - 10_000_000
            output.write_bytes(b"ready")
            with patch.object(ui.time, "sleep"):
                self.assertEqual(ui._wait_for_export_file(output, started_ns=started_ns, poll=0), output)

    def test_select_export_only_from_current_window_and_draft_title(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_same_name = root / "11月25日 (1).mov"
            old_same_name.write_bytes(b"old")
            new_same_name = root / "11月25日 (1)_export.mov"
            new_same_name.write_bytes(b"new stable mov")
            unrelated = root / "other-draft.mov"
            unrelated.write_bytes(b"unrelated")
            started_ns = old_same_name.stat().st_mtime_ns + 1
            new_same_name.touch()

            selected = ui._select_export_candidate(
                [old_same_name, new_same_name, unrelated],
                draft_title="11月25日 (1)",
                started_ns=started_ns,
            )

            self.assertEqual(selected, new_same_name)

    def test_multiple_new_exports_for_same_draft_are_ambiguous(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = root / "draft.mov"
            second = root / "draft_export.mov"
            first.write_bytes(b"one")
            second.write_bytes(b"two")
            started_ns = min(first.stat().st_mtime_ns, second.stat().st_mtime_ns) - 1

            with self.assertRaisesRegex(RuntimeError, "EXPORT_RESULT_AMBIGUOUS"):
                ui._select_export_candidate(
                    [first, second], draft_title="draft", started_ns=started_ns
                )


class JianyingFrameRateTests(unittest.TestCase):
    def test_rational_frame_rate_is_parsed_without_missing_fraction_import(self):
        self.assertAlmostEqual(ui._parse_frame_rate("60000/1001"), 60000 / 1001)
        self.assertAlmostEqual(ui._parse_frame_rate("60/1"), 60.0)

    def test_invalid_frame_rate_uses_documented_fallback(self):
        self.assertEqual(ui._parse_frame_rate("N/A"), 30.0)


if __name__ == "__main__":
    unittest.main()
