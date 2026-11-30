from __future__ import annotations

import tempfile
import unittest
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

from src.excel_input import read_first_column, read_keyword_specs


class ExcelInputTest(unittest.TestCase):
    def _country_workbook(self, path: Path, rows: list[tuple[str, str, bytes | None]], photo_header: str = "产品图1") -> None:
        sheet_rows = [f'<row r="1"><c r="A1" t="inlineStr"><is><t>国家</t></is></c><c r="B1" t="inlineStr"><is><t>keyword</t></is></c><c r="C1" t="inlineStr"><is><t>{escape(photo_header)}</t></is></c></row>']
        pictures, relationships = [], []
        files = {
            "xl/workbook.xml": '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Sheet1" r:id="rId1"/></sheets></workbook>',
            "xl/_rels/workbook.xml.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>',
        }
        for number, (country, keyword, image) in enumerate(rows, 2):
            image_cell = ""
            if image is not None:
                image_cell = f'<c r="C{number}" t="str"><f>DISPIMG(&quot;ID_{number}&quot;,1)</f></c>'
                pictures.append(f'<etc:cellImage><xdr:pic><xdr:nvPicPr><xdr:cNvPr id="{number}" name="ID_{number}"/></xdr:nvPicPr><xdr:blipFill><a:blip r:embed="rId{number}"/></xdr:blipFill></xdr:pic></etc:cellImage>')
                relationships.append(f'<Relationship Id="rId{number}" Target="media/image{number}.png"/>')
                files[f"xl/media/image{number}.png"] = image
            sheet_rows.append(f'<row r="{number}"><c r="A{number}" t="inlineStr"><is><t>{escape(country)}</t></is></c><c r="B{number}" t="inlineStr"><is><t>{escape(keyword)}</t></is></c>{image_cell}</row>')
        files["xl/worksheets/sheet1.xml"] = '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>' + "".join(sheet_rows) + '</sheetData></worksheet>'
        files["xl/cellimages.xml"] = '<etc:cellImages xmlns:etc="http://www.wps.cn/officeDocument/2017/etCustomData" xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">' + "".join(pictures) + '</etc:cellImages>'
        files["xl/_rels/cellimages.xml.rels"] = '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' + "".join(relationships) + '</Relationships>'
        with zipfile.ZipFile(path, "w") as archive:
            for name, value in files.items():
                archive.writestr(name, value)

    def test_country_keyword_and_product_image_remain_row_bound(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "keywords.xlsx"
            self._country_workbook(path, [
                (" 美国 ", " Product ", b"red-product"),
                ("英国", "Product", b"blue-product"),
                ("美国", "Product", b"blue-product"),
                ("", "Product", None),
                ("美国", "Product", b"red-product"),
            ])

            specs = read_keyword_specs(path, root / "references", "https://docs.qq.com/sheet/example?tab=A")

            self.assertEqual(len(specs), 4)
            self.assertEqual([spec.country for spec in specs], ["美国", "英国", "美国", ""])
            self.assertEqual([spec.source_row for spec in specs], [2, 3, 4, 5])
            self.assertEqual({spec.keyword for spec in specs}, {"Product"})
            self.assertEqual(specs[0].reference_images[0].read_bytes(), b"red-product")
            self.assertEqual(specs[1].reference_images[0].read_bytes(), b"blue-product")
            self.assertNotEqual(specs[0].reference_fingerprint, specs[1].reference_fingerprint)
            self.assertEqual(specs[1].reference_fingerprint, specs[2].reference_fingerprint)
            self.assertEqual(specs[3].reference_images, ())
            self.assertEqual(len({spec.context_id for spec in specs}), 4)
            self.assertEqual(specs[0].source_document, "https://docs.qq.com/sheet/example?tab=A")

    def test_context_and_image_identity_survive_row_and_cache_path_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = "https://docs.qq.com/sheet/example?tab=A"
            path = root / "keywords.xlsx"
            rows = [("美国", "Product", b"red-product"), ("英国", "Other", None)]
            self._country_workbook(path, rows)
            before = read_keyword_specs(path, root / "references", source)[0]
            self._country_workbook(path, list(reversed(rows)))
            after = read_keyword_specs(path, root / "other-references", source)[1]
            self.assertNotEqual(before.source_row, after.source_row)
            self.assertNotEqual(before.reference_images, after.reference_images)
            self.assertEqual(before.context_id, after.context_id)
            self.assertEqual(before.reference_fingerprint, after.reference_fingerprint)
            other_document = read_keyword_specs(path, root / "references", source.replace("tab=A", "tab=B"))[1]
            self.assertNotEqual(after.context_id, other_document.context_id)

    def test_changed_product_pixels_invalidate_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "keywords.xlsx"
            self._country_workbook(path, [("美国", "Product", b"original-product")])
            before = read_keyword_specs(path, root / "references")[0]
            self._country_workbook(path, [("美国", "Product", b"changed-product")])
            after = read_keyword_specs(path, root / "references")[0]
            self.assertNotEqual(before.context_id, after.context_id)
            self.assertNotEqual(before.reference_fingerprint, after.reference_fingerprint)

    def test_actual_sixth_photo_column_is_not_silently_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "keywords.xlsx"
            self._country_workbook(path, [("巴西", "Product", b"sixth-product-photo")], photo_header="photo6")
            spec = read_keyword_specs(path, root / "references")[0]
            self.assertEqual(len(spec.reference_images), 1)
            self.assertEqual(spec.reference_images[0].read_bytes(), b"sixth-product-photo")

    def test_first_column_header_trim_and_dedupe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "keywords.xlsx"
            files = {
                "xl/workbook.xml": '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Sheet1" r:id="rId1"/></sheets></workbook>',
                "xl/_rels/workbook.xml.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>',
                "xl/worksheets/sheet1.xml": '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>搜索词</t></is></c></row><row r="2"><c r="A2" t="inlineStr"><is><t> engine </t></is></c></row><row r="3"><c r="A3" t="inlineStr"><is><t>ENGINE</t></is></c></row><row r="4"><c r="A4" t="inlineStr"><is><t> makeup </t></is></c></row></sheetData></worksheet>',
            }
            with zipfile.ZipFile(path, "w") as archive:
                for name, value in files.items():
                    archive.writestr(name, value)
            self.assertEqual(read_first_column(path), ["engine", "makeup"])

    def test_wps_dispimg_product_reference_is_extracted_from_photo_column(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "keywords.xlsx"
            image_id = "ID_PRODUCT"
            files = {
                "xl/workbook.xml": '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Sheet1" r:id="rId1"/></sheets></workbook>',
                "xl/_rels/workbook.xml.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>',
                "xl/sharedStrings.xml": '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><si><t>keyword</t></si><si><t>photo1</t></si><si><t>photo2</t></si><si><t>Quasi Collagen Glow</t></si></sst>',
                "xl/worksheets/sheet1.xml": f'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c><c r="C1" t="s"><v>2</v></c></row><row r="2"><c r="A2" t="s"><v>3</v></c><c r="B2" t="str"><f>_xlfn.DISPIMG(&quot;{image_id}&quot;,1)</f><v>=DISPIMG(&quot;{image_id}&quot;,1)</v></c></row></sheetData></worksheet>',
                "xl/cellimages.xml": f'<etc:cellImages xmlns:etc="http://www.wps.cn/officeDocument/2017/etCustomData" xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><etc:cellImage><xdr:pic><xdr:nvPicPr><xdr:cNvPr id="1" name="{image_id}"/></xdr:nvPicPr><xdr:blipFill><a:blip r:embed="rId1"/></xdr:blipFill></xdr:pic></etc:cellImage></etc:cellImages>',
                "xl/_rels/cellimages.xml.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Target="media/image1.png"/></Relationships>',
                "xl/media/image1.png": b"test-product-image",
            }
            with zipfile.ZipFile(path, "w") as archive:
                for name, value in files.items():
                    archive.writestr(name, value)

            specs = read_keyword_specs(path, root / "references")

            self.assertEqual(len(specs), 1)
            self.assertEqual(specs[0].keyword, "Quasi Collagen Glow")
            self.assertEqual(len(specs[0].reference_images), 1)
            self.assertEqual(specs[0].reference_images[0].read_bytes(), b"test-product-image")
            self.assertTrue(specs[0].reference_fingerprint)
            self.assertEqual(specs[0].image_error, "")

    def test_standard_excel_drawing_image_is_extracted_from_photo_column(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "keywords.xlsx"
            files = {
                "xl/workbook.xml": '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Sheet1" r:id="rId1"/></sheets></workbook>',
                "xl/_rels/workbook.xml.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>',
                "xl/sharedStrings.xml": '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><si><t>keyword</t></si><si><t>photo1</t></si><si><t>photo2</t></si><si><t>Product</t></si></sst>',
                "xl/worksheets/sheet1.xml": '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c><c r="C1" t="s"><v>2</v></c></row><row r="2"><c r="A2" t="s"><v>3</v></c></row></sheetData><drawing r:id="rIdDrawing"/></worksheet>',
                "xl/worksheets/_rels/sheet1.xml.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rIdDrawing" Target="../drawings/drawing1.xml"/></Relationships>',
                "xl/drawings/drawing1.xml": '<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><xdr:oneCellAnchor><xdr:from><xdr:col>1</xdr:col><xdr:row>1</xdr:row></xdr:from><xdr:pic><xdr:blipFill><a:blip r:embed="rIdImage"/></xdr:blipFill></xdr:pic></xdr:oneCellAnchor></xdr:wsDr>',
                "xl/drawings/_rels/drawing1.xml.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rIdImage" Target="media/image1.png"/></Relationships>',
                "xl/drawings/media/image1.png": b"standard-product-image",
            }
            with zipfile.ZipFile(path, "w") as archive:
                for name, value in files.items():
                    archive.writestr(name, value)

            specs = read_keyword_specs(path, root / "references")

            self.assertEqual(len(specs), 1)
            self.assertEqual(specs[0].keyword, "Product")
            self.assertEqual(len(specs[0].reference_images), 1)
            self.assertEqual(specs[0].reference_images[0].read_bytes(), b"standard-product-image")
            self.assertEqual(specs[0].image_error, "")

    def test_missing_dispimg_relationship_requires_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "keywords.xlsx"
            files = {
                "xl/workbook.xml": '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Sheet1" r:id="rId1"/></sheets></workbook>',
                "xl/_rels/workbook.xml.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>',
                "xl/sharedStrings.xml": '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><si><t>keyword</t></si><si><t>photo1</t></si><si><t>Product</t></si></sst>',
                "xl/worksheets/sheet1.xml": '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row><row r="2"><c r="A2" t="s"><v>2</v></c><c r="B2" t="str"><f>_xlfn.DISPIMG(&quot;ID_MISSING&quot;,1)</f></c></row></sheetData></worksheet>',
            }
            with zipfile.ZipFile(path, "w") as archive:
                for name, value in files.items():
                    archive.writestr(name, value)

            specs = read_keyword_specs(path, root / "references")

            self.assertEqual(specs[0].reference_images, ())
            self.assertIn("photo1 image relationship missing", specs[0].image_error)


if __name__ == "__main__":
    unittest.main()
