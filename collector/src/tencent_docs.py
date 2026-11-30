from __future__ import annotations

import time
import zipfile
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .browser import BrowserClient
from .excel_input import KeywordSpec, read_keyword_specs


class TencentDocsLoginRequired(RuntimeError):
    pass


class TencentDocsExportUnavailable(RuntimeError):
    pass


_LOGIN_MARKERS = ("此文档已设置权限，请登录后使用", "请选择登录方式")
_FILE_LABELS = ("文件", "file")
_EXPORT_LABELS = ("导出", "导出为", "export", "export as")
_EXCEL_LABELS = (
    "本地Excel表格 (.xlsx)",
    "本地 Excel 表格 (.xlsx)",
    "Excel",
    "XLSX",
    "Microsoft Excel",
    "Excel 工作簿",
    "导出为 Excel",
    "导出为 XLSX",
)


def _controls(page: Any) -> list[dict[str, str]]:
    result = page.evaluate(
        r"""() => {
            const visible = element => {
                const style = getComputedStyle(element);
                const rect = element.getBoundingClientRect();
                return style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 0 && rect.height > 0;
            };
            const seen = new Set();
            return Array.from(document.querySelectorAll("a,button,[role='button'],[role='menuitem'],[role='menuitemradio'],[title],[aria-label]"))
                .filter(visible)
                .map(element => ({
                    label: (element.innerText || element.getAttribute('aria-label') || element.getAttribute('title') || '').replace(/\s+/g, ' ').trim(),
                    href: element.href || '',
                }))
                .filter(item => item.label && !seen.has(`${item.label}|${item.href}`) && seen.add(`${item.label}|${item.href}`))
                .slice(0, 100);
        }"""
    )
    if not isinstance(result, list):
        return []
    return [item for item in result if isinstance(item, dict) and isinstance(item.get("label"), str)]


def _control_preview(page: Any) -> str:
    labels = [item["label"] for item in _controls(page) if len(item["label"]) <= 80][:10]
    return ", ".join(labels) if labels else "none"


def _find_labeled_control(page: Any, labels: tuple[str, ...]) -> dict[str, Any] | None:
    result = page.evaluate(
        r"""(wanted) => {
            const visible = element => {
                const style = getComputedStyle(element);
                const rect = element.getBoundingClientRect();
                return style.display !== 'none' && style.visibility !== 'hidden' && style.opacity !== '0' && rect.width > 0 && rect.height > 0;
            };
            const normalized = text => text.normalize('NFKC').replace(/\s+/g, ' ').trim().toLocaleLowerCase();
            const wantedLabels = wanted.map(normalized).filter(Boolean);
            const selector = "a,button,[role='button'],[role='menuitem'],[role='menuitemradio'],[title],[aria-label]";
            const candidates = [];
            Array.from(document.querySelectorAll(selector)).forEach((source, order) => {
                const target = source.matches("a,button,[role='button'],[role='menuitem'],[role='menuitemradio']")
                    ? source
                    : source.closest("a,button,[role='button'],[role='menuitem'],[role='menuitemradio']") || source;
                if (!visible(target)) return;
                const values = [source.getAttribute('aria-label'), source.getAttribute('title'), source.innerText]
                    .map(value => (value || '').replace(/\s+/g, ' ').trim())
                    .filter(Boolean);
                let best = null;
                values.forEach(value => {
                    const text = normalized(value);
                    wantedLabels.forEach(item => {
                        let match = 3;
                        if (text === item) match = 0;
                        else if (text.startsWith(item) || text.endsWith(item)) match = 1;
                        else if (text.includes(item) && text.length <= 160) match = 2;
                        if (match < 3 && (!best || match < best.match || (match === best.match && value.length < best.label.length))) {
                            best = { match, label: value };
                        }
                    });
                });
                if (!best) return;
                const inMenu = Boolean(target.closest("[role='menu'],[role='listbox']"));
                candidates.push({ target, order, match: best.match, label: best.label, inMenu });
            });
            candidates.sort((left, right) =>
                left.match - right.match ||
                Number(right.inMenu) - Number(left.inMenu) ||
                left.label.length - right.label.length ||
                left.order - right.order
            );
            const selected = candidates[0];
            if (!selected) return null;
            const target = selected.target;
            target.scrollIntoView({ block: 'center', inline: 'center' });
            const rect = target.getBoundingClientRect();
            return { label: selected.label, href: target.href || '', x: rect.x + rect.width / 2, y: rect.y + rect.height / 2 };
        }""",
        list(labels),
    )
    if not isinstance(result, dict) or not result.get("label"):
        return None
    if not isinstance(result.get("x"), (int, float)) or not isinstance(result.get("y"), (int, float)):
        return None
    return result


def _wait_for_labeled_control(page: Any, labels: tuple[str, ...], timeout_ms: int) -> dict[str, Any] | None:
    attempts = max(1, timeout_ms // 100 + 1)
    for attempt in range(attempts):
        result = _find_labeled_control(page, labels)
        if result is not None:
            return result
        if attempt + 1 < attempts:
            page.wait_for_timeout(100)
    return None


def _click_control(page: Any, control: dict[str, Any]) -> dict[str, str]:
    page.click_at(float(control["x"]), float(control["y"]))
    return {"label": str(control["label"]), "href": str(control.get("href") or "")}


def _hover_control(page: Any, control: dict[str, Any]) -> None:
    page.hover_at(float(control["x"]), float(control["y"]))


def _click_labeled_control(page: Any, labels: tuple[str, ...], stage: str, timeout_ms: int = 0) -> dict[str, str]:
    result = _wait_for_labeled_control(page, labels, timeout_ms)
    if result is not None:
        return _click_control(page, result)
    raise TencentDocsExportUnavailable(
        f"Tencent Docs {stage} control was not found. Actual visible controls: {_control_preview(page)}"
    )


def _select_excel_export(page: Any, menu_timeout_ms: int = 3_000, retries: int = 3) -> dict[str, str]:
    last_stage = "file menu"
    for _attempt in range(retries):
        excel = _wait_for_labeled_control(page, _EXCEL_LABELS, 100)
        if excel is not None:
            return _click_control(page, excel)

        export = _wait_for_labeled_control(page, _EXPORT_LABELS, 100)
        if export is None:
            file_control = _wait_for_labeled_control(page, _FILE_LABELS, menu_timeout_ms)
            if file_control is None:
                last_stage = "file menu"
                continue
            _click_control(page, file_control)
            export = _wait_for_labeled_control(page, _EXPORT_LABELS, menu_timeout_ms)
        if export is None:
            last_stage = "export"
            continue

        _hover_control(page, export)
        excel = _wait_for_labeled_control(page, _EXCEL_LABELS, menu_timeout_ms)
        if excel is None:
            _click_control(page, export)
            excel = _wait_for_labeled_control(page, _EXCEL_LABELS, menu_timeout_ms)
        if excel is not None:
            return _click_control(page, excel)
        last_stage = "Excel export"

    raise TencentDocsExportUnavailable(
        f"Tencent Docs {last_stage} control was not found after {retries} menu attempts. "
        f"Actual visible controls: {_control_preview(page)}"
    )


def _write_xlsx(cache_path: Path, data: bytes) -> None:
    if not data.startswith(b"PK\x03\x04"):
        raise TencentDocsExportUnavailable("Tencent Docs export was not an .xlsx file")
    try:
        with zipfile.ZipFile(BytesIO(data)) as archive:
            if not any(name.startswith("xl/") for name in archive.namelist()):
                raise TencentDocsExportUnavailable("Tencent Docs export did not contain an Excel workbook")
            if archive.testzip() is not None:
                raise TencentDocsExportUnavailable("Tencent Docs export is corrupted")
    except zipfile.BadZipFile as exc:
        raise TencentDocsExportUnavailable("Tencent Docs export is not a valid Excel workbook") from exc
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = cache_path.with_suffix(cache_path.suffix + ".part")
    temporary.write_bytes(data)
    temporary.replace(cache_path)


def _file_snapshot(directory: Path) -> dict[Path, tuple[int, int]]:
    return {
        path.resolve(): (path.stat().st_mtime_ns, path.stat().st_size)
        for path in directory.iterdir()
        if path.is_file()
    }


def _wait_for_download(directory: Path, before: dict[Path, tuple[int, int]], timeout_s: int) -> Path | None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        for path in directory.iterdir():
            if not path.is_file() or path.suffix.casefold() not in {".xlsx", ".xls"}:
                continue
            current = (path.stat().st_mtime_ns, path.stat().st_size)
            if before.get(path.resolve()) == current or current[1] == 0:
                continue
            time.sleep(0.5)
            if path.exists() and path.stat().st_size == current[1]:
                return path
        time.sleep(0.2)
    return None


def _export_xlsx(page: Any, config: dict[str, Any]) -> Path:
    cache_path = Path(config["tencent_docs_cache_path"])
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    before = _file_snapshot(cache_path.parent)
    download_error = ""
    try:
        page.set_download_path(str(cache_path.parent))
    except RuntimeError as exc:
        download_error = str(exc)

    excel_control = _select_excel_export(page)

    href = excel_control["href"]
    max_bytes = int(config["tencent_docs_max_export_bytes"])
    if href and not href.startswith("javascript:"):
        try:
            _write_xlsx(cache_path, page.fetch_bytes(href, max_bytes))
            return cache_path
        except RuntimeError as exc:
            download_error = str(exc)

    downloaded = _wait_for_download(
        cache_path.parent,
        before,
        int(config["tencent_docs_export_timeout_s"]),
    )
    if downloaded is not None:
        _write_xlsx(cache_path, downloaded.read_bytes())
        if downloaded.resolve() != cache_path.resolve():
            downloaded.unlink()
        return cache_path
    detail = f"; fetch/download error: {download_error}" if download_error else ""
    raise TencentDocsExportUnavailable(
        "Tencent Docs did not provide an Excel export file after the verified UI actions"
        f"{detail}. Actual visible controls: {_control_preview(page)}"
    )


def read_tencent_keyword_specs(browser: BrowserClient, config: dict[str, Any], logger: Any) -> list[KeywordSpec]:
    url = str(config.get("tencent_docs_url", "")).strip()
    if not url:
        raise ValueError("tencent_docs_url is required when keyword_source=tencent_docs")
    if browser.context is None:
        browser.connect()
    page = browser.context.new_page()
    page.set_default_timeout(int(config.get("search_timeout_ms", 60_000)))
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=int(config.get("search_timeout_ms", 60_000)))
        page.wait_for_timeout(int(config.get("page_wait_ms", 7_000)))
        body = page.locator("body").inner_text(timeout=5_000)
        if any(marker in body for marker in _LOGIN_MARKERS):
            browser.preserve_manual_page(page)
            raise TencentDocsLoginRequired(
                "Tencent Docs is not signed in. Log in once in the preserved Chrome window, then rerun python run.py. "
                "The existing chrome-profile keeps this session; the project does not store passwords or export cookies."
            )
        exported = _export_xlsx(page, config)
        source = urlsplit(url)
        source_document = urlunsplit((source.scheme, source.netloc, source.path, urlencode([
            (key, value) for key, value in parse_qsl(source.query) if key == "tab"
        ]), ""))
        specs = read_keyword_specs(exported, Path(config["data_dir"]) / "product_references", source_document=source_document)
        logger.info("loaded Tencent Docs keyword sheet: keywords=%d", len(specs))
        return specs
    finally:
        browser.close_page(page)
