from __future__ import annotations

import errno
import hashlib
import importlib
import json
import logging
import re
import sys
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree as ET

from common import file_hash, save_json


class TencentSyncError(RuntimeError):
    pass


_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
_LOGIN_MARKERS = ("此文档已设置权限，请登录后使用", "请选择登录方式", "安全验证", "验证后继续", "verify you are human")
_NAME_BOX = "input.bar-label"
_FORMULA_BOX = "#alloy-simple-text-editor"


def _column(number: int) -> str:
    result = ""
    while number:
        number, digit = divmod(number - 1, 26)
        result = chr(65 + digit) + result
    return result


def read_workbook(path: Path) -> dict:
    """Read the exported values and formulas without changing either worksheet."""
    with zipfile.ZipFile(path) as archive:
        shared = []
        if "xl/sharedStrings.xml" in archive.namelist():
            shared = ["".join(t.text or "" for t in item.iterfind(".//m:t", _NS))
                      for item in ET.fromstring(archive.read("xl/sharedStrings.xml")).findall("m:si", _NS)]
        relationships = {item.get("Id"): item.get("Target") for item in ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))}
        result = {}
        for sheet in ET.fromstring(archive.read("xl/workbook.xml")).findall("m:sheets/m:sheet", _NS):
            target = relationships[sheet.get(_REL)]
            filename = target.lstrip("/") if target.startswith("/") else str(PurePosixPath("xl") / target)
            cells, formulas = {}, {}
            for cell in ET.fromstring(archive.read(filename)).findall("m:sheetData/m:row/m:c", _NS):
                value = cell.findtext("m:v", "", _NS)
                if cell.get("t") == "s" and value:
                    value = shared[int(value)]
                elif cell.get("t") == "inlineStr":
                    value = "".join(t.text or "" for t in cell.iterfind(".//m:t", _NS))
                coordinate = cell.get("r")
                if value:
                    cells[coordinate] = value
                formula = cell.find("m:f", _NS)
                if formula is not None:
                    formulas[coordinate] = formula.text or ""
            result[sheet.get("name")] = {"cells": cells, "formulas": formulas}
        return result


def _text(value) -> str:
    value = " ".join(str(value).split())
    if not value or len(value) > 32767:
        raise TencentSyncError("tencent_prompt_cell_empty_or_too_long")
    return value


def _literal(value: str) -> str:
    # Tencent's formula editor keeps this prefix in its XLSX export. It avoids
    # numeric rounding and formula evaluation; compare the stored text exactly.
    return "'" + value if value.isdigit() or value.startswith(("=", "+", "-", "@")) else value


def prompt_headers() -> list[str]:
    headers = ["keyword"]
    for number in range(1, 21):
        headers.extend((f"prompt{number}", f"negative prompt{number}"))
    return headers + ["国家", "video_id", "context_id", "prompt_hash"]


def _unliteral(value: str) -> str:
    if value.startswith("'") and (value[1:].isdigit() or value[1:2] in ("=", "+", "-", "@")):
        return value[1:]
    return value


def read_prompt_row(workbook: dict, sheet_name: str, entry: dict) -> dict:
    if sheet_name not in workbook:
        raise TencentSyncError(f"tencent_target_sheet_not_in_export:{sheet_name}")
    cells, formulas = workbook[sheet_name]["cells"], workbook[sheet_name]["formulas"]
    for column, header in enumerate(prompt_headers(), 1):
        address = f"{_column(column)}1"
        if address in formulas or cells.get(address) != header:
            raise TencentSyncError(f"tencent_prompt_header_mismatch:{address}")
    keyword, country, video_id, context_id = [_text(entry.get(key, ""))
                                               for key in ("keyword", "country", "video_id", "context_id")]
    rows = sorted({int(re.search(r"\d+$", address).group()) for address in cells.keys() | formulas.keys()} - {1})
    matches = [row for row in rows
               if cells.get(f"AQ{row}") in (video_id, _literal(video_id)) and cells.get(f"AR{row}") == context_id]
    if not matches:
        raise TencentSyncError("tencent_prompt_video_context_row_missing")
    if len(matches) != 1:
        raise TencentSyncError("tencent_duplicate_video_context_rows")
    row = matches[0]
    addresses = [f"{_column(column)}{row}" for column in range(1, 46)]
    if any(address in formulas for address in addresses):
        raise TencentSyncError("tencent_prompt_row_contains_formula")
    if re.sub(r"^\d+\.\s*", "", cells.get(f"A{row}", "")) != keyword or cells.get(f"AP{row}") != country:
        raise TencentSyncError("tencent_existing_context_identity_conflict")
    raw_values = [_text(cells.get(f"{_column(column)}{row}", "")) for column in range(2, 42)]
    stored_hash = cells.get(f"AS{row}", "")
    if not re.fullmatch(r"[a-f0-9]{64}", stored_hash):
        raise TencentSyncError("tencent_prompt_hash_missing_or_invalid")
    values = raw_values
    # Preserve genuine apostrophes when the stored values already match. Only
    # decode Tencent's formula/numeric text prefix when that matches the hash.
    digest = hashlib.sha256(json.dumps([keyword, country, video_id, context_id, values], ensure_ascii=False).encode()).hexdigest()
    if digest != stored_hash:
        values = [_unliteral(value) for value in raw_values]
        digest = hashlib.sha256(json.dumps([keyword, country, video_id, context_id, values], ensure_ascii=False).encode()).hexdigest()
    if digest != stored_hash:
        raise TencentSyncError("tencent_prompt_hash_mismatch")
    jobs = [{"id": f"BG{index:02d}", "scene": f"Tencent row {row} BG{index:02d}",
             "prompt": values[(index - 1) * 2], "negative_prompt": values[(index - 1) * 2 + 1]}
            for index in range(1, 21)]
    return {"row": row, "prompt_hash": digest, "jobs": jobs}


def build_plan(workbook: dict, sheet_name: str, entry: dict, prompts: dict, journal: dict | None = None) -> dict:
    jobs = prompts.get("jobs", [])
    if len(jobs) != 20 or [job.get("id") for job in jobs] != [f"BG{i:02d}" for i in range(1, 21)]:
        raise TencentSyncError("tencent_sync_requires_20_ordered_prompt_pairs")
    keyword = _text(entry.get("keyword", ""))
    context_id = _text(entry.get("context_id", ""))
    video_id = _text(entry.get("video_id", ""))
    country = _text(entry.get("country", ""))
    headers = prompt_headers()
    values = []
    for job in jobs:
        values.extend((_text(job.get("prompt", "")), _text(job.get("negative_prompt", ""))))
    digest = hashlib.sha256(json.dumps([keyword, country, video_id, context_id, values], ensure_ascii=False).encode()).hexdigest()
    if sheet_name not in workbook:
        raise TencentSyncError(f"tencent_target_sheet_not_in_export:{sheet_name}")
    cells, formulas = workbook[sheet_name]["cells"], workbook[sheet_name]["formulas"]
    expected = {}
    for column, header in enumerate(headers, 1):
        address = f"{_column(column)}1"
        if address in formulas or cells.get(address, "") not in ("", header):
            raise TencentSyncError(f"tencent_existing_header_conflict:{address}")
        expected[address] = header
    rows = sorted({int(re.search(r"\d+$", address).group()) for address in cells.keys() | formulas.keys()} - {1})
    matches = [row for row in rows if cells.get(f"AQ{row}") in (video_id, _literal(video_id)) and cells.get(f"AR{row}") == context_id]
    if len(matches) > 1:
        raise TencentSyncError("tencent_duplicate_video_context_rows")
    if matches:
        row = matches[0]
        label = cells.get(f"A{row}", "")
        if re.sub(r"^\d+\.\s*", "", label) != keyword or cells.get(f"AP{row}") != country:
            raise TencentSyncError("tencent_existing_context_identity_conflict")
        if cells.get(f"AS{row}", "") not in ("", digest):
            raise TencentSyncError("tencent_existing_context_has_different_prompts")
    elif journal and journal.get("status") == "pending" and journal.get("video_id") == video_id and journal.get("context_id") == context_id and journal.get("prompt_hash") == digest:
        row = int(journal["row"])
        label = _text(journal["label"])
        if row < 2 or re.sub(r"^\d+\.\s*", "", label) != keyword:
            raise TencentSyncError("tencent_pending_row_identity_invalid")
    else:
        row = max([1] + rows) + 1
        sequence = max([0] + [int(match.group(1)) for old_row in rows
                              if (match := re.match(r"^(\d+)\.\s", cells.get(f"A{old_row}", "")))]) + 1
        label = f"{sequence}. {keyword}"
    values = [label] + values + [country, video_id, context_id, digest]
    for column, value in enumerate(values, 1):
        address = f"{_column(column)}{row}"
        if cells.get(address) != value:
            value = _literal(value)
        values[column - 1] = value
        if address in formulas or cells.get(address, "") not in ("", value):
            raise TencentSyncError(f"tencent_existing_cell_conflict:{address}")
        expected[address] = value
    return {"row": row, "headers": headers, "values": values, "expected": expected, "prompt_hash": digest,
            "write_header": any(cells.get(f"{_column(i)}1", "") != value for i, value in enumerate(headers, 1)),
            "write_row": any(cells.get(f"{_column(i)}{row}", "") != value for i, value in enumerate(values, 1))}


def verify_write(before: dict, after: dict, sheet_name: str, expected: dict) -> None:
    if before.keys() != after.keys():
        raise TencentSyncError("tencent_sheet_list_changed_during_write")
    for name in before:
        old, new = before[name], after[name]
        if old["formulas"] != new["formulas"]:
            raise TencentSyncError(f"tencent_formula_changed:{name}")
        for address in old["cells"].keys() | new["cells"].keys():
            wanted = expected.get(address, old["cells"].get(address, "")) if name == sheet_name else old["cells"].get(address, "")
            if new["cells"].get(address, "") != wanted:
                raise TencentSyncError(f"tencent_readback_mismatch:{name}!{address}")
    for address, value in expected.items():
        if after[sheet_name]["cells"].get(address, "") != value:
            raise TencentSyncError(f"tencent_readback_missing:{sheet_name}!{address}")


def _modules(config: dict):
    root = Path(config["tiktok_project_root"]).resolve()
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    browser_module = importlib.import_module("src.browser")
    export_module = importlib.import_module("src.tencent_docs")
    if Path(browser_module.__file__).resolve().parents[1] != root:
        raise TencentSyncError("tencent_browser_module_root_mismatch")
    return root, browser_module.BrowserClient, export_module._export_xlsx


def _select_cell(page, address: str) -> None:
    found = page.evaluate("selector => { const e=document.querySelector(selector); if (!e) return false; e.focus(); e.select(); return true; }", _NAME_BOX)
    if not found:
        raise TencentSyncError("tencent_verified_name_box_missing")
    page._transport.command("Input.insertText", {"text": address})
    for event_type in ("keyDown", "keyUp"):
        page._transport.command("Input.dispatchKeyEvent", {"type": event_type, "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        selected = page.evaluate("selector => { const e=document.querySelector(selector); return e && document.activeElement !== e ? e.value : null; }", _NAME_BOX)
        if selected == address:
            return
        if "请输入有效范围" in page.locator("body").inner_text():
            break
        page.wait_for_timeout(100)
    raise TencentSyncError(f"tencent_cell_selection_failed:{address}")


def _ensure_columns(page) -> None:
    # The inspected sheet initially has only A:Z. Append, never insert among data.
    for number in range(1, len(prompt_headers()) + 1):
        address = f"{_column(number)}1"
        try:
            _select_cell(page, address)
        except TencentSyncError as exc:
            if not str(exc).startswith("tencent_cell_selection_failed:"):
                raise
            control = page.evaluate("""() => {
                const e = document.querySelector('.expand-one-col-button[title="向右增加一列"]');
                if (!e) return null;
                const r = e.getBoundingClientRect();
                return r.width > 0 && r.height > 0 ? {x:r.x+r.width/2, y:r.y+r.height/2} : null;
            }""")
            if not control or "请输入有效范围" not in page.locator("body").inner_text():
                raise TencentSyncError(f"tencent_cannot_append_required_column:{address}") from exc
            page.click_at(control["x"], control["y"])
            page.wait_for_timeout(150)
            _select_cell(page, address)


def _write_cell(page, address: str, value: str) -> None:
    _select_cell(page, address)
    current = page.evaluate("selector => document.querySelector(selector)?.innerText", _FORMULA_BOX)
    if current is None:
        raise TencentSyncError("tencent_verified_formula_editor_missing")
    if current.strip("\n") == value:
        return
    if current.strip():
        raise TencentSyncError(f"tencent_cell_changed_before_write:{address}")
    page.evaluate("""selector => {
        const e = document.querySelector(selector);
        e.focus();
        const range = document.createRange();
        range.selectNodeContents(e);
        const selection = getSelection();
        selection.removeAllRanges();
        selection.addRange(range);
    }""", _FORMULA_BOX)
    # Spreadsheet numeric coercion would corrupt 19-digit TikTok video IDs.
    literal = _literal(value)
    page._transport.command("Input.insertText", {"text": literal})
    for event_type in ("keyDown", "keyUp"):
        page._transport.command("Input.dispatchKeyEvent", {"type": event_type, "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
    page.wait_for_timeout(100)
    _select_cell(page, address)
    actual = page.evaluate("selector => document.querySelector(selector)?.innerText", _FORMULA_BOX)
    if str(actual).strip("\n") not in (value, literal):
        raise TencentSyncError(f"tencent_editor_commit_failed:{address}")


def _connection_lost(error: Exception) -> bool:
    while error is not None:
        if isinstance(error, OSError) and error.errno in (errno.ECONNRESET, errno.ECONNABORTED, errno.ECONNREFUSED, errno.EPIPE):
            return True
        if isinstance(error, RuntimeError) and str(error) in ("CDP websocket closed", "CDP websocket closed unexpectedly"):
            return True
        error = error.reason if isinstance(error, URLError) else error.__cause__
        if not isinstance(error, Exception):
            return False
    return False


def sync_prompts(entry: dict, prompts: dict, directory: Path, config: dict) -> dict:
    attempts = max(1, int(config.get("read_retries", 3)))
    for attempt in range(attempts):
        try:
            return _sync_prompts_once(entry, prompts, directory, config)
        except (OSError, RuntimeError) as exc:
            if not _connection_lost(exc) or attempt + 1 == attempts:
                raise
            # Re-export on the new connection and resume the journaled row.
            # Never replay an individual cell write with an unknown result.
            logging.getLogger("video_auto.tencent_sync").warning("Tencent Chrome connection lost; reconnecting and rechecking saved cells (%s/%s)", attempt + 2, attempts)
            time.sleep(float(config.get("retry_backoff_s", 2)))


@contextmanager
def _prompt_sheet(config: dict):
    target = str(config.get("tencent_docs_url", ""))
    parsed = urlsplit(target)
    tab = parse_qs(parsed.query).get("tab", [""])[0]
    if parsed.scheme != "https" or parsed.hostname != "docs.qq.com" or not tab or not parsed.path.startswith("/sheet/"):
        raise TencentSyncError("tencent_docs_url_requires_https_sheet_and_tab")
    root, BrowserClient, export_xlsx = _modules(config)
    cache = Path(config["output_dir"]) / "tencent_sync" / "target_snapshot.xlsx"
    browser_config = {
        "cdp_endpoint": config.get("cdp_endpoint", "http://127.0.0.1:9222"),
        "profile_path": config.get("profile_path", root / "chrome-profile"),
        "search_timeout_ms": int(config.get("tencent_page_timeout_s", 60)) * 1000,
        "page_wait_ms": int(config.get("tencent_page_wait_s", 7)) * 1000,
        "tencent_docs_cache_path": cache,
        "tencent_docs_max_export_bytes": int(config.get("tencent_max_export_bytes", 50000000)),
        "tencent_docs_export_timeout_s": int(config.get("tencent_export_timeout_s", 60)),
        # A run can sync many videos. Keep the one persistent-profile Chrome
        # process alive so the next video does not race its shutdown/profile lock.
        "keep_chrome_running": True,
    }
    browser = BrowserClient(browser_config, root, logging.getLogger("video_auto.tencent_sync"))
    page = None
    try:
        browser.connect()
        page = browser.open(target)
        body = page.locator("body").inner_text(timeout=5000)
        if any(marker.casefold() in body.casefold() for marker in _LOGIN_MARKERS):
            browser.preserve_manual_page(page)
            raise TencentSyncError("tencent_login_or_verification_required:complete_in_preserved_Chrome")
        if parse_qs(urlsplit(page.url).query).get("tab", [""])[0] != tab:
            raise TencentSyncError("tencent_target_tab_changed")
        sheet_name = page.evaluate("() => document.querySelector('.tab-bar-item-selected[role=tab]')?.getAttribute('aria-label')")
        if not sheet_name or (config.get("tencent_sheet_name") and sheet_name != config["tencent_sheet_name"]):
            raise TencentSyncError("tencent_selected_sheet_name_mismatch")
        yield page, sheet_name, target, browser_config, export_xlsx
    finally:
        if page is not None:
            try:
                page._transport.command("Page.setDownloadBehavior", {"behavior": "default"})
            except (OSError, RuntimeError):
                logging.getLogger("video_auto.tencent_sync").warning("Tencent export download-path reset unavailable; browser page will be closed unless login is required")
        browser.close_page(page)
        try:
            browser.close()
        except (ConnectionError, ProcessLookupError):
            logging.getLogger("video_auto.tencent_sync").warning("Chrome disconnected during cleanup; saved sync state is preserved")


def read_synced_prompts(entry: dict, directory: Path, config: dict) -> dict:
    attempts = max(1, int(config.get("read_retries", 3)))
    for attempt in range(attempts):
        try:
            return _read_synced_prompts_once(entry, directory, config)
        except (OSError, RuntimeError) as exc:
            if not _connection_lost(exc) or attempt + 1 == attempts:
                raise
            logging.getLogger("video_auto.tencent_sync").warning("Tencent Chrome connection lost; re-exporting prompt input (%s/%s)", attempt + 2, attempts)
            time.sleep(float(config.get("retry_backoff_s", 2)))


def _read_synced_prompts_once(entry: dict, directory: Path, config: dict) -> dict:
    with _prompt_sheet(config) as (_page, sheet_name, target, browser_config, export_xlsx):
        exported = export_xlsx(_page, browser_config)
        parsed = read_prompt_row(read_workbook(exported), sheet_name, entry)
        source = {"url": target, "sheet": sheet_name, "row": parsed["row"],
                  "video_id": entry["video_id"], "context_id": entry["context_id"],
                  "country": entry["country"], "keyword": entry["keyword"],
                  "prompt_hash": parsed["prompt_hash"], "export_sha256": file_hash(exported),
                  "read_at": int(time.time())}
        result = {"method": "tencent_docs", "context": entry, "jobs": parsed["jobs"], "source": source}
        save_json(directory / "cloud_prompts.json", result)
        print(f"Tencent prompt input verified keyword={entry['keyword']} video_id={entry['video_id']} row={parsed['row']} pairs=20", flush=True)
        return result


def _sync_prompts_once(entry: dict, prompts: dict, directory: Path, config: dict) -> dict:
    if not config.get("tencent_sync_enabled", False):
        return {"status": "disabled"}
    state_path = directory / "tencent_sync.json"
    with _prompt_sheet(config) as (page, sheet_name, target, browser_config, export_xlsx):
        before = read_workbook(export_xlsx(page, browser_config))
        previous = json.loads(state_path.read_text()) if state_path.exists() else None
        if previous and (previous.get("url") != target or previous.get("sheet") != sheet_name):
            previous = None
        plan = build_plan(before, sheet_name, entry, prompts, previous)
        state = {"status": "pending", "url": target, "sheet": sheet_name, "row": plan["row"],
                 "video_id": entry["video_id"], "context_id": entry["context_id"], "prompt_hash": plan["prompt_hash"], "label": plan["values"][0]}
        save_json(state_path, state)
        backup = directory / "tencent_sync_before.json"
        if not backup.exists():
            save_json(backup, {"url": target, "workbook": before})
        if plan["write_header"] or plan["write_row"]:
            _ensure_columns(page)
        for address, value in plan["expected"].items():
            if before[sheet_name]["cells"].get(address, "") != value:
                _write_cell(page, address, value)
        if plan["write_header"] or plan["write_row"]:
            page.wait_for_timeout(int(config.get("tencent_save_wait_s", 3)) * 1000)
            deadline = time.monotonic() + int(config.get("tencent_save_timeout_s", 30))
            while True:
                after = read_workbook(export_xlsx(page, browser_config))
                try:
                    verify_write(before, after, sheet_name, plan["expected"])
                    break
                except TencentSyncError as exc:
                    if not str(exc).startswith("tencent_readback_missing:") or time.monotonic() >= deadline:
                        raise
                    page.wait_for_timeout(2000)
        state.update(status="verified", verified_at=int(time.time()), pairs=20)
        save_json(state_path, state)
        print(f"Tencent prompts verified keyword={entry['keyword']} video_id={entry['video_id']} row={plan['row']} pairs=20")
        return state
