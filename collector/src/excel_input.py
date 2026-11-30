from __future__ import annotations

import json
import posixpath
import re
import zipfile
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from xml.etree import ElementTree as ET


NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
XDR_NS = "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
DRAWING_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"

KEYWORD_HEADERS = {"keyword", "keywords", "search", "searchterm", "搜索词", "关键词"}
COUNTRY_HEADERS = {"国家", "country"}
PHOTO_HEADER = re.compile(r"(?:photo|产品图)[1-9][0-9]*$")
DISPLAY_IMAGE = re.compile(r"(?:_xlfn\.)?DISPIMG\(\s*&quot;([^&]+)&quot;|(?:_xlfn\.)?DISPIMG\(\s*\"([^\"]+)\"", re.IGNORECASE)


@dataclass(frozen=True)
class KeywordSpec:
    keyword: str
    reference_images: tuple[Path, ...]
    reference_fingerprint: str
    image_error: str = ""
    country: str = ""
    source_row: int = 0
    source_document: str = ""
    context_id: str = ""


def _tag(name: str) -> str:
    return f"{{{NS}}}{name}"


def _column_number(cell_ref: str) -> int:
    letters = re.match(r"[A-Z]+", cell_ref.upper())
    if not letters:
        return 0
    result = 0
    for char in letters.group(0):
        result = result * 26 + ord(char) - 64
    return result


def _cell_text(cell: ET.Element, shared: list[str]) -> str:
    value = cell.find(_tag("v"))
    inline = cell.find(_tag("is"))
    if inline is not None:
        return "".join(node.text or "" for node in inline.iter(_tag("t")))
    if value is None:
        return ""
    if cell.attrib.get("t") == "s":
        index = int(value.text or "0")
        return shared[index] if index < len(shared) else ""
    return value.text or ""


def _normalize_header(value: str) -> str:
    return "".join(value.casefold().split())


def _clean_keyword(value: str) -> str:
    return " ".join(value.replace("\u00a0", " ").split())


def _shared_strings(zf: zipfile.ZipFile) -> list[str]:
    try:
        root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    except KeyError:
        return []
    values: list[str] = []
    for item in root.findall(_tag("si")):
        values.append("".join(node.text or "" for node in item.iter(_tag("t"))))
    return values


def _worksheet_path(zf: zipfile.ZipFile) -> str:
    workbook = ET.fromstring(zf.read("xl/workbook.xml"))
    first = workbook.find(f"{{{NS}}}sheets/{{{NS}}}sheet")
    if first is None:
        raise ValueError("workbook has no worksheets")
    rel_id = first.attrib.get(f"{{{REL_NS}}}id")
    if not rel_id:
        raise ValueError("first worksheet has no relationship")
    rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
    for rel in rels.findall(f"{{{PKG_REL_NS}}}Relationship"):
        if rel.attrib.get("Id") == rel_id:
            target = rel.attrib["Target"]
            return posixpath.normpath(posixpath.join("xl", target))
    raise ValueError(f"worksheet relationship {rel_id} not found")


def _sheet_cells(zf: zipfile.ZipFile) -> dict[int, dict[int, tuple[str, str]]]:
    shared = _shared_strings(zf)
    sheet = ET.fromstring(zf.read(_worksheet_path(zf)))
    cells: dict[int, dict[int, tuple[str, str]]] = {}
    for row in sheet.findall(f".//{{{NS}}}row"):
        row_number = int(row.attrib.get("r", "0") or 0)
        if not row_number:
            continue
        row_cells: dict[int, tuple[str, str]] = {}
        for cell in row.findall(f"{{{NS}}}c"):
            column = _column_number(cell.attrib.get("r", ""))
            if not column:
                continue
            formula = cell.findtext(_tag("f")) or ""
            row_cells[column] = (_cell_text(cell, shared), formula)
        if row_cells:
            cells[row_number] = row_cells
    return cells


def _relationship_targets(zf: zipfile.ZipFile, relationships_path: str, owner_path: str) -> dict[str, str]:
    relationships = ET.fromstring(zf.read(relationships_path))
    return {
        relation.attrib["Id"]: posixpath.normpath(posixpath.join(posixpath.dirname(owner_path), relation.attrib["Target"]))
        for relation in relationships.findall(f"{{{PKG_REL_NS}}}Relationship")
        if relation.attrib.get("Id") and relation.attrib.get("Target") and relation.attrib.get("TargetMode") != "External"
    }


def _cell_image_members(zf: zipfile.ZipFile) -> dict[str, str]:
    """Map WPS/Excel DISPIMG ids to their package media files."""
    try:
        images = ET.fromstring(zf.read("xl/cellimages.xml"))
    except KeyError:
        return {}
    relationship_targets = _relationship_targets(zf, "xl/_rels/cellimages.xml.rels", "xl/cellimages.xml")
    members: dict[str, str] = {}
    for picture in images.findall(f".//{{{XDR_NS}}}pic"):
        properties = picture.find(f".//{{{XDR_NS}}}cNvPr")
        blip = picture.find(f".//{{{DRAWING_NS}}}blip")
        if properties is None or blip is None:
            continue
        image_id = properties.attrib.get("name", "")
        relation_id = blip.attrib.get(f"{{{REL_NS}}}embed", "")
        member = relationship_targets.get(relation_id)
        if image_id and member and member in zf.namelist():
            members[image_id] = member
    return members


def _drawing_image_members(zf: zipfile.ZipFile) -> dict[tuple[int, int], str]:
    """Map normal Excel drawing anchors to one-based worksheet coordinates."""
    try:
        worksheet_path = _worksheet_path(zf)
        worksheet = ET.fromstring(zf.read(worksheet_path))
        drawing = worksheet.find(f"{{{NS}}}drawing")
        drawing_relation_id = drawing.attrib.get(f"{{{REL_NS}}}id") if drawing is not None else ""
        if not drawing_relation_id:
            return {}
        worksheet_relationships = posixpath.join(
            posixpath.dirname(worksheet_path),
            "_rels",
            f"{posixpath.basename(worksheet_path)}.rels",
        )
        drawing_path = _relationship_targets(zf, worksheet_relationships, worksheet_path).get(drawing_relation_id)
        if not drawing_path:
            return {}
        drawing_relationships = posixpath.join(
            posixpath.dirname(drawing_path),
            "_rels",
            f"{posixpath.basename(drawing_path)}.rels",
        )
        image_targets = _relationship_targets(zf, drawing_relationships, drawing_path)
        drawing_root = ET.fromstring(zf.read(drawing_path))
    except KeyError:
        return {}

    members: dict[tuple[int, int], str] = {}
    anchors = [
        *drawing_root.findall(f"{{{XDR_NS}}}oneCellAnchor"),
        *drawing_root.findall(f"{{{XDR_NS}}}twoCellAnchor"),
    ]
    for anchor in anchors:
        origin = anchor.find(f"{{{XDR_NS}}}from")
        if origin is None:
            continue
        try:
            row = int(origin.findtext(f"{{{XDR_NS}}}row") or "") + 1
            column = int(origin.findtext(f"{{{XDR_NS}}}col") or "") + 1
        except ValueError:
            continue
        blip = anchor.find(f".//{{{DRAWING_NS}}}blip")
        relationship_id = blip.attrib.get(f"{{{REL_NS}}}embed", "") if blip is not None else ""
        member = image_targets.get(relationship_id)
        if member and member in zf.namelist():
            members.setdefault((row, column), member)
    return members


def _display_image_id(formula: str) -> str | None:
    match = DISPLAY_IMAGE.search(formula)
    if not match:
        return None
    return match.group(1) or match.group(2)


def _extract_reference_image(zf: zipfile.ZipFile, member: str, output_dir: Path) -> Path:
    payload = zf.read(member)
    suffix = Path(member).suffix.casefold() or ".img"
    digest = sha256(payload).hexdigest()
    target = output_dir / f"{digest}{suffix}"
    if target.exists() and sha256(target.read_bytes()).hexdigest() == digest:
        return target
    output_dir.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".part")
    temporary.write_bytes(payload)
    temporary.replace(target)
    return target


def read_keyword_specs(path: str | Path, reference_dir: str | Path, source_document: str = "") -> list[KeywordSpec]:
    """Read row-bound country, keyword and optional embedded product references."""
    path = Path(path)
    if path.suffix.casefold() != ".xlsx":
        raise ValueError("only .xlsx input is supported; save legacy .xls as .xlsx first")
    reference_dir = Path(reference_dir)
    source_document = source_document or str(path.resolve())
    with zipfile.ZipFile(path) as zf:
        rows = _sheet_cells(zf)
        header_row = next(
            (
                row_number
                for row_number, cells in rows.items()
                if any(_normalize_header(value) in KEYWORD_HEADERS for value, _formula in cells.values())
            ),
            None,
        )
        header_cells = rows.get(header_row, {}) if header_row else {}
        keyword_column = next(
            (column for column, (value, _formula) in header_cells.items() if _normalize_header(value) in KEYWORD_HEADERS),
            1,
        )
        country_column = next(
            (column for column, (value, _formula) in header_cells.items() if _normalize_header(value) in COUNTRY_HEADERS),
            0,
        )
        photo_columns = {
            _normalize_header(value): column
            for column, (value, _formula) in header_cells.items()
            if PHOTO_HEADER.fullmatch(_normalize_header(value))
        }
        image_members = _cell_image_members(zf)
        drawing_image_members = _drawing_image_members(zf)
        specs: dict[str, KeywordSpec] = {}
        for row_number, cells in rows.items():
            if header_row is not None and row_number <= header_row:
                continue
            keyword = _clean_keyword(cells.get(keyword_column, ("", ""))[0])
            if not keyword:
                continue
            if header_row is None and row_number == min(rows) and _normalize_header(keyword) in KEYWORD_HEADERS:
                continue
            country = _clean_keyword(cells.get(country_column, ("", ""))[0])
            images: list[Path] = []
            image_errors: list[str] = []
            for header in sorted(photo_columns):
                column = photo_columns[header]
                value, formula = cells.get(column, ("", ""))
                image_id = _display_image_id(formula)
                member = image_members.get(image_id) if image_id else drawing_image_members.get((row_number, column))
                if member is None:
                    if image_id:
                        image_errors.append(f"{header} image relationship missing")
                    elif value.strip() or formula.strip():
                        image_errors.append(f"{header} is not an embedded image; insert the product image into this cell")
                    continue
                images.append(_extract_reference_image(zf, member, reference_dir))
            images = list(dict.fromkeys(images))
            image_digests = sorted({sha256(image.read_bytes()).hexdigest() for image in images})
            fingerprint = sha256("\n".join(image_digests).encode("utf-8")).hexdigest()[:16] if images else ""
            errors = "; ".join(image_errors)
            context = [source_document, country, keyword.casefold(), fingerprint, errors]
            context_id = sha256(json.dumps(context, ensure_ascii=False).encode("utf-8")).hexdigest()[:24]
            specs.setdefault(context_id, KeywordSpec(keyword, tuple(images), fingerprint, errors, country, row_number, source_document, context_id))
    return list(specs.values())


def read_first_column(path: str | Path) -> list[str]:
    """Read non-empty, trimmed, de-duplicated values from the first XLSX column."""
    path = Path(path)
    if path.suffix.casefold() != ".xlsx":
        raise ValueError("only .xlsx input is supported; save legacy .xls as .xlsx first")
    with zipfile.ZipFile(path) as zf:
        raw = [cells[1][0] for _row, cells in sorted(_sheet_cells(zf).items()) if 1 in cells]

    values: list[str] = []
    seen: set[str] = set()
    for item in raw:
        item = _clean_keyword(item)
        if not item:
            continue
        if not values and item.casefold() in {"keyword", "keywords", "search", "search term", "搜索词", "关键词"}:
            continue
        key = item.casefold()
        if key not in seen:
            seen.add(key)
            values.append(item)
    return values
