from __future__ import annotations

import tempfile
import unittest
import zipfile
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

from src.excel_input import KeywordSpec
from src.pipeline import Pipeline
from src.tencent_docs import TencentDocsLoginRequired, _FILE_LABELS, _click_labeled_control, _select_excel_export, _write_xlsx, read_tencent_keyword_specs


class _Body:
    def __init__(self, text: str):
        self.text = text

    def inner_text(self, timeout: int | None = None) -> str:
        return self.text


class _Page:
    def __init__(self, text: str):
        self.text = text
        self.gotos: list[str] = []

    def set_default_timeout(self, _timeout: int) -> None:
        pass

    def goto(self, url: str, **_kwargs) -> None:
        self.gotos.append(url)

    def wait_for_timeout(self, _milliseconds: int) -> None:
        pass

    def locator(self, _selector: str) -> _Body:
        return _Body(self.text)


class _Browser:
    def __init__(self, page: _Page):
        self.context = self
        self.page = page
        self.manual_page = None
        self.closed_pages: list[_Page] = []

    def new_page(self) -> _Page:
        return self.page

    def preserve_manual_page(self, page: _Page) -> None:
        self.manual_page = page

    def close_page(self, page: _Page) -> None:
        if page is not self.manual_page:
            self.closed_pages.append(page)


class _ClickPage:
    def __init__(self):
        self.wanted = None
        self.clicks: list[tuple[float, float]] = []

    def evaluate(self, _expression: str, argument=None):
        self.wanted = argument
        return {"label": "file", "href": "", "x": 320, "y": 48}

    def click_at(self, x: float, y: float) -> None:
        self.clicks.append((x, y))


class _DelayedMenuPage:
    def __init__(self, hover_opens: bool = True):
        self.hover_opens = hover_opens
        self.file_clicks = 0
        self.export_hovered = False
        self.export_clicked = False
        self.excel_polls = 0
        self.clicks: list[tuple[float, float]] = []
        self.hovers: list[tuple[float, float]] = []

    def evaluate(self, _expression: str, argument=None):
        if "file" in argument:
            return {"label": "file", "href": "", "x": 10, "y": 10}
        if "export" in argument:
            if self.file_clicks < 2:
                return None
            return {"label": "导出为", "href": "", "x": 20, "y": 20}
        if "Excel" in argument:
            if not self.export_hovered and not self.export_clicked:
                return None
            self.excel_polls += 1
            if self.excel_polls < 2:
                return None
            return {"label": "本地Excel表格 (.xlsx)", "href": "", "x": 30, "y": 30}
        return None

    def wait_for_timeout(self, _milliseconds: int) -> None:
        pass

    def hover_at(self, x: float, y: float) -> None:
        self.hovers.append((x, y))
        if self.hover_opens and (x, y) == (20.0, 20.0):
            self.export_hovered = True

    def click_at(self, x: float, y: float) -> None:
        self.clicks.append((x, y))
        if (x, y) == (10.0, 10.0):
            self.file_clicks += 1
        elif (x, y) == (20.0, 20.0):
            self.export_clicked = True


class TencentDocsInputTest(unittest.TestCase):
    def _config(self, root: Path) -> dict:
        return {
            "tencent_docs_url": "https://docs.qq.com/sheet/example",
            "tencent_docs_cache_path": root / "data" / "keywords.xlsx",
            "tencent_docs_max_export_bytes": 1024,
            "tencent_docs_export_timeout_s": 1,
            "search_timeout_ms": 1,
            "page_wait_ms": 0,
            "data_dir": root / "data",
        }

    def test_login_required_preserves_real_page_and_never_exports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            page = _Page("此文档已设置权限，请登录后使用。\n立即登录")
            browser = _Browser(page)
            with patch("src.tencent_docs._export_xlsx") as export:
                with self.assertRaises(TencentDocsLoginRequired):
                    read_tencent_keyword_specs(browser, self._config(Path(tmp)), logger=object())

            export.assert_not_called()
            self.assertIs(browser.manual_page, page)
            self.assertEqual(browser.closed_pages, [])

    def test_tencent_source_does_not_read_local_excel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.yaml").write_text("keyword_source: tencent_docs\n", encoding="utf-8")
            pipeline = Pipeline(root, root / "config.yaml")
            expected = [KeywordSpec("Cloud keyword", (), "fingerprint")]
            with patch("src.pipeline.read_tencent_keyword_specs", return_value=expected) as cloud, patch(
                "src.pipeline.read_keyword_specs", side_effect=AssertionError("local Excel must not be read")
            ):
                specs = pipeline._read_keyword_specs(object())

            self.assertEqual(specs, expected)
            cloud.assert_called_once()

    def test_export_passes_stable_document_and_sheet_identity_to_parser(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self._config(root)
            config["tencent_docs_url"] += "?_t=12345&nlc=1&tab=BB08J2#ignored"
            exported = config["tencent_docs_cache_path"]
            browser = _Browser(_Page("文档内容"))
            with patch("src.tencent_docs._export_xlsx", return_value=exported), patch(
                "src.tencent_docs.read_keyword_specs", return_value=[]
            ) as parser:
                read_tencent_keyword_specs(browser, config, Mock())
            parser.assert_called_once_with(
                exported, root / "data" / "product_references",
                source_document="https://docs.qq.com/sheet/example?tab=BB08J2",
            )
            self.assertEqual(browser.closed_pages, [browser.page])

    def test_file_menu_accepts_actual_english_label_and_uses_real_click(self) -> None:
        page = _ClickPage()
        control = _click_labeled_control(page, _FILE_LABELS, "file menu")

        self.assertIn("file", page.wanted)
        self.assertEqual(control, {"label": "file", "href": ""})
        self.assertEqual(page.clicks, [(320.0, 48.0)])

    def test_export_reopens_file_menu_and_waits_for_delayed_submenu(self) -> None:
        page = _DelayedMenuPage()

        control = _select_excel_export(page, menu_timeout_ms=100, retries=3)

        self.assertEqual(control, {"label": "本地Excel表格 (.xlsx)", "href": ""})
        self.assertEqual(page.file_clicks, 2)
        self.assertEqual(page.hovers[-1], (20.0, 20.0))
        self.assertNotIn((20.0, 20.0), page.clicks)
        self.assertEqual(page.clicks[-1], (30.0, 30.0))

    def test_export_click_is_only_a_fallback_when_hover_does_not_open_submenu(self) -> None:
        page = _DelayedMenuPage(hover_opens=False)
        page.file_clicks = 2

        control = _select_excel_export(page, menu_timeout_ms=100, retries=1)

        self.assertEqual(control, {"label": "本地Excel表格 (.xlsx)", "href": ""})
        self.assertIn((20.0, 20.0), page.hovers)
        self.assertEqual(page.clicks[-2:], [(20.0, 20.0), (30.0, 30.0)])

    def test_xlsx_export_validation_accepts_a_real_zip_workbook(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            payload = BytesIO()
            with zipfile.ZipFile(payload, "w") as archive:
                archive.writestr("xl/workbook.xml", "<workbook />")
            destination = Path(tmp) / "keywords.xlsx"

            _write_xlsx(destination, payload.getvalue())

            self.assertEqual(destination.read_bytes(), payload.getvalue())


if __name__ == "__main__":
    unittest.main()
