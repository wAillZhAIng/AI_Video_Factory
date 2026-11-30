import copy
import errno
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch
import zipfile

from tencent_sync import TencentSyncError, _column, _connection_lost, _select_cell, _sync_prompts_once, _write_cell, build_plan, prompt_headers, read_prompt_row, read_synced_prompts, read_workbook, sync_prompts, verify_write


class TencentSyncTests(unittest.TestCase):
    def setUp(self):
        self.book = {"产品详情": {"cells": {"A1": "国家", "B1": "keyword", "A2": "巴西", "B2": "Product"}, "formulas": {}},
                     "提示词": {"cells": {"A1": "keyword", "B1": "prompt1", "C1": "negative prompt1"}, "formulas": {}}}
        self.entry = {"keyword": "Product", "country": "巴西", "video_id": "7684094807290989854", "context_id": "context-a"}
        self.prompts = {"jobs": [{"id": f"BG{i:02d}", "prompt": f"scene {i}", "negative_prompt": f"avoid {i}"} for i in range(1, 21)]}

    def populate(self, book, plan):
        result = copy.deepcopy(book)
        result["提示词"]["cells"].update(plan["expected"])
        return result

    def test_order_and_identity_columns_match_real_sheet(self):
        plan = build_plan(self.book, "提示词", self.entry, self.prompts)
        self.assertEqual(plan["row"], 2)
        self.assertEqual(plan["expected"]["A2"], "1. Product")
        self.assertEqual(plan["expected"]["B2"], "scene 1")
        self.assertEqual(plan["expected"]["C2"], "avoid 1")
        self.assertEqual(plan["expected"]["AN2"], "scene 20")
        self.assertEqual(plan["expected"]["AO2"], "avoid 20")
        self.assertEqual(plan["expected"]["AQ2"], "'" + self.entry["video_id"])
        self.assertEqual(len(prompt_headers()), 45)
        self.assertEqual(_column(45), "AS")

    def test_exact_repeat_is_read_only(self):
        plan = build_plan(self.book, "提示词", self.entry, self.prompts)
        second = build_plan(self.populate(self.book, plan), "提示词", self.entry, self.prompts)
        self.assertEqual(second["row"], 2)
        self.assertFalse(second["write_header"])
        self.assertFalse(second["write_row"])

    def test_existing_unquoted_video_id_is_preserved(self):
        first = build_plan(self.book, "提示词", self.entry, self.prompts)
        book = self.populate(self.book, first)
        book["提示词"]["cells"]["AQ2"] = self.entry["video_id"]
        second = build_plan(book, "提示词", self.entry, self.prompts)
        self.assertEqual(second["row"], 2)
        self.assertFalse(second["write_row"])
        self.assertEqual(second["expected"]["AQ2"], self.entry["video_id"])

    def test_formula_like_prompt_is_stored_as_literal_text(self):
        self.prompts["jobs"][0]["prompt"] = "=Do not evaluate this prompt"
        first = build_plan(self.book, "提示词", self.entry, self.prompts)
        self.assertEqual(first["expected"]["B2"], "'=Do not evaluate this prompt")
        second = build_plan(self.populate(self.book, first), "提示词", self.entry, self.prompts)
        self.assertFalse(second["write_row"])

    def test_same_keyword_different_source_appends(self):
        first = build_plan(self.book, "提示词", self.entry, self.prompts)
        book = self.populate(self.book, first)
        second = build_plan(book, "提示词", {**self.entry, "video_id": "different"}, self.prompts)
        self.assertEqual(second["row"], 3)
        self.assertEqual(second["values"][0], "2. Product")
        verify_write(book, self.populate(book, second), "提示词", second["expected"])

    def test_same_keyword_different_country_context_appends(self):
        first = build_plan(self.book, "提示词", self.entry, self.prompts)
        second = build_plan(self.populate(self.book, first), "提示词", {**self.entry, "country": "美国", "context_id": "context-b"}, self.prompts)
        self.assertEqual(second["row"], 3)

    def test_unmanaged_keyword_row_is_not_overwritten(self):
        self.book["提示词"]["cells"].update(A2="Product", B2="Human written prompt")
        plan = build_plan(self.book, "提示词", self.entry, self.prompts)
        self.assertEqual(plan["row"], 3)
        self.assertEqual(self.book["提示词"]["cells"]["B2"], "Human written prompt")

    def test_conflicting_header_blocks_all_writes(self):
        self.book["提示词"]["cells"]["D1"] = "Existing unrelated notes"
        with self.assertRaisesRegex(TencentSyncError, "header_conflict:D1"):
            build_plan(self.book, "提示词", self.entry, self.prompts)

    def test_different_prompt_version_does_not_overwrite_existing(self):
        first = build_plan(self.book, "提示词", self.entry, self.prompts)
        book = self.populate(self.book, first)
        self.prompts["jobs"][0]["prompt"] = "changed"
        with self.assertRaisesRegex(TencentSyncError, "different_prompts"):
            build_plan(book, "提示词", self.entry, self.prompts)

    def test_incomplete_row_recovers_before_identity_columns_written(self):
        first = build_plan(self.book, "提示词", self.entry, self.prompts)
        book = copy.deepcopy(self.book)
        book["提示词"]["cells"].update(A2=first["values"][0], B2="scene 1")
        journal = {"status": "pending", "row": 2, "label": first["values"][0], "prompt_hash": first["prompt_hash"], **self.entry}
        recovered = build_plan(book, "提示词", self.entry, self.prompts, journal)
        self.assertEqual(recovered["row"], 2)
        self.assertTrue(recovered["write_row"])

    def test_pending_conflicting_cell_blocks_recovery(self):
        first = build_plan(self.book, "提示词", self.entry, self.prompts)
        book = copy.deepcopy(self.book)
        book["提示词"]["cells"].update(A2=first["values"][0], B2="Other person's edit")
        journal = {"status": "pending", "row": 2, "label": first["values"][0], "prompt_hash": first["prompt_hash"], **self.entry}
        with self.assertRaisesRegex(TencentSyncError, "existing_cell_conflict:B2"):
            build_plan(book, "提示词", self.entry, self.prompts, journal)

    def test_requires_complete_ordered_twenty_pairs(self):
        self.prompts["jobs"] = list(reversed(self.prompts["jobs"]))
        with self.assertRaisesRegex(TencentSyncError, "20_ordered"):
            build_plan(self.book, "提示词", self.entry, self.prompts)

    def test_readback_detects_other_sheet_changes(self):
        plan = build_plan(self.book, "提示词", self.entry, self.prompts)
        after = self.populate(self.book, plan)
        after["产品详情"]["cells"]["A2"] = "wrong"
        with self.assertRaisesRegex(TencentSyncError, "readback_mismatch:产品详情!A2"):
            verify_write(self.book, after, "提示词", plan["expected"])

    def test_readback_detects_missing_cells_and_formula_changes(self):
        plan = build_plan(self.book, "提示词", self.entry, self.prompts)
        after = self.populate(self.book, plan)
        del after["提示词"]["cells"]["AS2"]
        with self.assertRaisesRegex(TencentSyncError, "readback_missing:提示词!AS2"):
            verify_write(self.book, after, "提示词", plan["expected"])
        after["提示词"]["formulas"]["Z20"] = "1+2"
        with self.assertRaisesRegex(TencentSyncError, "formula_changed"):
            verify_write(self.book, after, "提示词", plan["expected"])

    def test_disabled_does_not_import_browser(self):
        with patch("tencent_sync._modules") as modules:
            self.assertEqual(sync_prompts({}, {}, Path("unused"), {})["status"], "disabled")
            modules.assert_not_called()

    def test_bad_url_blocks_before_browser(self):
        with self.assertRaisesRegex(TencentSyncError, "requires_https"):
            sync_prompts({}, {}, Path("unused"), {"tencent_sync_enabled": True, "tencent_docs_url": "https://docs.qq.com/sheet/test"})

    def test_sync_keeps_persistent_profile_chrome_for_next_video(self):
        captured = {}

        class Browser:
            def __init__(self, config, root, logger):
                captured.update(config)
                self._chrome_process = None
                self._manual_action_required = False
                self.keep_chrome_running = bool(config.get("keep_chrome_running"))

            def connect(self):
                raise RuntimeError("stop_before_network")

            def close_page(self, page):
                pass

            def close(self):
                pass

        config = {
            "tencent_sync_enabled": True,
            "tencent_docs_url": "https://docs.qq.com/sheet/document?tab=prompt",
            "tiktok_project_root": ".",
            "output_dir": ".",
        }
        with patch("tencent_sync._modules", return_value=(Path("."), Browser, Mock())), self.assertRaisesRegex(RuntimeError, "stop_before_network"):
            _sync_prompts_once(self.entry, self.prompts, Path("unused"), config)
        self.assertTrue(captured["keep_chrome_running"])

    def test_connection_reset_reopens_and_rechecks_existing_row(self):
        result = {"status": "verified", "row": 2, "pairs": 20}
        with patch("tencent_sync._sync_prompts_once", side_effect=[ConnectionResetError(errno.ECONNRESET, "Connection reset by peer"), result]) as attempt:
            with patch("tencent_sync.time.sleep"):
                self.assertEqual(sync_prompts(self.entry, self.prompts, Path("unused"), {"read_retries": 3}), result)
        self.assertEqual(attempt.call_count, 2)

    def test_connection_retry_is_bounded(self):
        with patch("tencent_sync._sync_prompts_once", side_effect=ConnectionResetError(errno.ECONNRESET, "reset")) as attempt:
            with patch("tencent_sync.time.sleep"), self.assertRaises(ConnectionResetError):
                sync_prompts(self.entry, self.prompts, Path("unused"), {"read_retries": 2})
        self.assertEqual(attempt.call_count, 2)

    def test_content_conflicts_are_never_retried(self):
        with patch("tencent_sync._sync_prompts_once", side_effect=TencentSyncError("tencent_existing_cell_conflict:B2")) as attempt:
            with self.assertRaisesRegex(TencentSyncError, "cell_conflict"):
                sync_prompts(self.entry, self.prompts, Path("unused"), {"read_retries": 3})
        self.assertEqual(attempt.call_count, 1)

    def test_unrelated_disk_error_is_not_a_connection_failure(self):
        self.assertFalse(_connection_lost(OSError(errno.ENOSPC, "No space left")))
        self.assertFalse(_connection_lost(RuntimeError("tencent_login_or_verification_required")))
        self.assertTrue(_connection_lost(RuntimeError("CDP websocket closed unexpectedly")))

    def test_long_video_id_uses_text_literal(self):
        page = Mock()
        page.evaluate.side_effect = ["\n", None, "'7684094807290989854"]
        with patch("tencent_sync._select_cell"):
            _write_cell(page, "AQ2", "7684094807290989854")
        self.assertIn(unittest.mock.call("Input.insertText", {"text": "'7684094807290989854"}), page._transport.command.call_args_list)

    def test_cell_selection_waits_for_committed_navigation(self):
        page = Mock()
        page.evaluate.side_effect = [True, None, "AS3", "AS2"]
        page.locator.return_value.inner_text.return_value = ""
        _select_cell(page, "AS2")
        self.assertEqual(page.wait_for_timeout.call_count, 2)

    def test_cell_selection_invalid_range_still_allows_column_expansion(self):
        page = Mock()
        page.evaluate.side_effect = [True, "Z1"]
        page.locator.return_value.inner_text.return_value = "请输入有效范围"
        with self.assertRaisesRegex(TencentSyncError, "cell_selection_failed:AA1"):
            _select_cell(page, "AA1")

    def test_cell_selection_has_bounded_timeout(self):
        page = Mock()
        page.evaluate.side_effect = [True, "AS3"]
        page.locator.return_value.inner_text.return_value = ""
        with patch("tencent_sync.time.monotonic", side_effect=[0, 1, 6]):
            with self.assertRaisesRegex(TencentSyncError, "cell_selection_failed:AS2"):
                _select_cell(page, "AS2")

    def test_cell_edit_race_cannot_overwrite_new_content(self):
        page = Mock()
        page.evaluate.return_value = "Human edit"
        with patch("tencent_sync._select_cell"), self.assertRaisesRegex(TencentSyncError, "cell_changed_before_write"):
            _write_cell(page, "B2", "Desired prompt")
        page._transport.command.assert_not_called()

    def test_export_reads_named_second_sheet_and_formulas(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.xlsx"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("xl/workbook.xml", '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="提示词" r:id="rId2"/></sheets></workbook>')
                archive.writestr("xl/_rels/workbook.xml.rels", '<Relationships><Relationship Id="rId2" Target="worksheets/sheet2.xml"/></Relationships>')
                archive.writestr("xl/sharedStrings.xml", '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><si><t>keyword</t></si></sst>')
                archive.writestr("xl/worksheets/sheet2.xml", '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="inlineStr"><is><t>prompt1</t></is></c><c r="C1"><f>1+2</f><v>3</v></c></row></sheetData></worksheet>')
            self.assertEqual(read_workbook(path)["提示词"], {"cells": {"A1": "keyword", "B1": "prompt1", "C1": "3"}, "formulas": {"C1": "1+2"}})


    def cloud_book(self):
        return self.populate(self.book, build_plan(self.book, "提示词", self.entry, self.prompts))

    def test_cloud_reader_returns_all_prompt_pairs_from_matched_row(self):
        book = self.cloud_book()
        before = copy.deepcopy(book)
        result = read_prompt_row(book, "提示词", self.entry)
        self.assertEqual(result["row"], 2)
        self.assertEqual([job["id"] for job in result["jobs"]], [f"BG{i:02d}" for i in range(1, 21)])
        self.assertEqual(result["jobs"][0]["prompt"], "scene 1")
        self.assertEqual(result["jobs"][-1]["negative_prompt"], "avoid 20")
        self.assertEqual(book, before)

    def test_cloud_reader_never_falls_back_to_keyword_only(self):
        with self.assertRaisesRegex(TencentSyncError, "video_context_row_missing"):
            read_prompt_row(self.cloud_book(), "提示词", {**self.entry, "video_id": "different"})
        with self.assertRaisesRegex(TencentSyncError, "video_context_row_missing"):
            read_prompt_row(self.cloud_book(), "提示词", {**self.entry, "context_id": "different"})

    def test_cloud_reader_rejects_duplicate_identity_rows(self):
        book = self.cloud_book()
        book["提示词"]["cells"].update({address[:-1] + "3": value
                                  for address, value in list(book["提示词"]["cells"].items()) if address.endswith("2")})
        with self.assertRaisesRegex(TencentSyncError, "duplicate_video_context_rows"):
            read_prompt_row(book, "提示词", self.entry)

    def test_cloud_reader_rejects_country_and_keyword_identity_conflicts(self):
        for key in ("country", "keyword"):
            with self.subTest(key=key), self.assertRaisesRegex(TencentSyncError, "identity_conflict"):
                read_prompt_row(self.cloud_book(), "提示词", {**self.entry, key: "different"})

    def test_cloud_reader_rejects_tampering_missing_hash_and_missing_pairs(self):
        for address, value, message in (("B2", "modified", "hash_mismatch"), ("AS2", "", "hash_missing"),
                                        ("C2", "", "cell_empty"), ("AO2", "", "cell_empty")):
            book = self.cloud_book()
            book["提示词"]["cells"][address] = value
            with self.subTest(address=address), self.assertRaisesRegex(TencentSyncError, message):
                read_prompt_row(book, "提示词", self.entry)

    def test_cloud_reader_rejects_row_and_header_formulas(self):
        for address, message in (("B2", "contains_formula"), ("AS2", "contains_formula"), ("B1", "header_mismatch")):
            book = self.cloud_book()
            book["提示词"]["formulas"][address] = "1+2"
            with self.subTest(address=address), self.assertRaisesRegex(TencentSyncError, message):
                read_prompt_row(book, "提示词", self.entry)

    def test_cloud_reader_requires_complete_headers_and_selected_sheet(self):
        book = self.cloud_book()
        del book["提示词"]["cells"]["AO1"]
        with self.assertRaisesRegex(TencentSyncError, "header_mismatch:AO1"):
            read_prompt_row(book, "提示词", self.entry)
        with self.assertRaisesRegex(TencentSyncError, "sheet_not_in_export"):
            read_prompt_row(book, "missing", self.entry)

    def test_cloud_reader_decodes_only_tencent_literal_prefix(self):
        self.prompts["jobs"][0].update(prompt="=Empty room", negative_prompt="-no people")
        self.prompts["jobs"][1].update(prompt="12345", negative_prompt="'Keep this apostrophe")
        result = read_prompt_row(self.cloud_book(), "提示词", self.entry)
        self.assertEqual(result["jobs"][0]["prompt"], "=Empty room")
        self.assertEqual(result["jobs"][0]["negative_prompt"], "-no people")
        self.assertEqual(result["jobs"][1]["prompt"], "12345")
        self.assertEqual(result["jobs"][1]["negative_prompt"], "'Keep this apostrophe")

    def test_cloud_reader_preserves_genuine_formula_like_apostrophe_if_hash_matches(self):
        self.prompts["jobs"][0]["prompt"] = "'=Keep this genuine apostrophe"
        result = read_prompt_row(self.cloud_book(), "提示词", self.entry)
        self.assertEqual(result["jobs"][0]["prompt"], "'=Keep this genuine apostrophe")

    def test_live_reader_exports_and_saves_provenance_without_cloud_writes(self):
        book = self.cloud_book()
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            exported = directory / "snapshot.xlsx"
            exported.write_bytes(b"export proof")
            page = Mock()
            exporter = Mock(return_value=exported)
            context = MagicMock()
            context.__enter__.return_value = (page, "提示词", "https://docs.qq.com/sheet/document?tab=prompt", {}, exporter)
            with patch("tencent_sync._prompt_sheet", return_value=context), patch("tencent_sync.read_workbook", return_value=book), \
                    patch("tencent_sync._write_cell") as write, patch("tencent_sync._ensure_columns") as expand:
                result = read_synced_prompts(self.entry, directory, {})
            self.assertEqual(result["method"], "tencent_docs")
            self.assertEqual(result["source"]["row"], 2)
            self.assertEqual(result["source"]["context_id"], self.entry["context_id"])
            self.assertEqual(len(result["source"]["export_sha256"]), 64)
            self.assertEqual(json.loads((directory / "cloud_prompts.json").read_text()), result)
            self.assertFalse((directory / "prompts.json").exists())
            exporter.assert_called_once_with(page, {})
            write.assert_not_called()
            expand.assert_not_called()

    def test_cloud_reader_connection_retry_is_bounded_and_conflicts_are_not_retried(self):
        with patch("tencent_sync._read_synced_prompts_once", side_effect=[ConnectionResetError(errno.ECONNRESET, "reset"), {"method": "tencent_docs"}]) as attempt:
            with patch("tencent_sync.time.sleep"):
                result = read_synced_prompts(self.entry, Path("unused"), {"read_retries": 2})
        self.assertEqual(result["method"], "tencent_docs")
        self.assertEqual(attempt.call_count, 2)
        with patch("tencent_sync._read_synced_prompts_once", side_effect=ConnectionResetError(errno.ECONNRESET, "reset")) as attempt:
            with patch("tencent_sync.time.sleep"), self.assertRaises(ConnectionResetError):
                read_synced_prompts(self.entry, Path("unused"), {"read_retries": 2})
        self.assertEqual(attempt.call_count, 2)
        with patch("tencent_sync._read_synced_prompts_once", side_effect=TencentSyncError("tencent_prompt_hash_mismatch")) as attempt:
            with self.assertRaisesRegex(TencentSyncError, "hash_mismatch"):
                read_synced_prompts(self.entry, Path("unused"), {"read_retries": 3})
        self.assertEqual(attempt.call_count, 1)


if __name__ == "__main__":
    unittest.main()
