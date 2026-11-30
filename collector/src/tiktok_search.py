from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import quote

from .browser import BrowserClient


VIDEO_URL = re.compile(r"https?://(?:www\.)?tiktok\.com/@[^\"'<>\s]+/(?:video|photo)/\d+")
RELATIVE_VIDEO_URL = re.compile(r"/(@[^\"'<>\s]+)/(?:video|photo)/(\d+)")
SEARCH_GRID = "main#grid-main"


@dataclass(frozen=True)
class SearchHit:
    url: str
    video_id: str


def search_url(keyword: str) -> str:
    return f"https://www.tiktok.com/search?q={quote(keyword)}"


def video_id(url: str) -> str | None:
    match = re.search(r"/(?:video|photo)/(\d+)", url)
    return match.group(1) if match else None


def author_from_url(url: str) -> str:
    match = re.search(r"/@([^/]+)/", url)
    return match.group(1) if match else ""


def collect_video_links(page) -> list[SearchHit]:
    links: list[str] = []
    for locator in page.locator('a[href*="/video/"], a[href*="/photo/"]').all():
        href = locator.get_attribute("href")
        if href:
            links.append(href if href.startswith("http") else f"https://www.tiktok.com{href}")
    html = page.content()
    links.extend(VIDEO_URL.findall(html))
    links.extend(f"https://www.tiktok.com{match.group(0)}" for match in RELATIVE_VIDEO_URL.finditer(html))
    result: list[SearchHit] = []
    seen: set[str] = set()
    for link in links:
        normalized = link.split("?", 1)[0]
        identifier = video_id(normalized)
        if identifier and identifier not in seen:
            seen.add(identifier)
            result.append(SearchHit(normalized, identifier))
    return result


def _scroll_search_grid(page) -> dict[str, int | bool]:
    return page.evaluate(
        f"""() => {{
            const grid = document.querySelector({SEARCH_GRID!r});
            if (!grid) return {{found: false, top: 0, height: 0, scrollHeight: 0}};
            const top = grid.scrollTop;
            const height = grid.clientHeight;
            const scrollHeight = grid.scrollHeight;
            grid.scrollBy({{top: Math.max(900, Math.round(height * 0.85)), behavior: 'instant'}});
            return {{found: true, top, height, scrollHeight}};
        }}"""
    )


def _search_grid_state(page) -> dict[str, int | bool]:
    return page.evaluate(
        f"""() => {{
            const grid = document.querySelector({SEARCH_GRID!r});
            if (!grid) return {{found: false, top: 0, height: 0, scrollHeight: 0}};
            return {{found: true, top: grid.scrollTop, height: grid.clientHeight, scrollHeight: grid.scrollHeight}};
        }}"""
    )


def collect_scrolled_video_links(browser: BrowserClient, page, keyword: str) -> list[SearchHit]:
    max_results = int(browser.config.get("search_max_results", 0))
    max_scrolls = int(browser.config.get("search_max_scrolls", 60))
    wait_ms = int(browser.config.get("search_scroll_wait_ms", 1800))
    stable_limit = int(browser.config.get("search_stable_rounds", 3))
    seen: dict[str, SearchHit] = {}
    stable_rounds = 0

    for scroll_round in range(max_scrolls + 1):
        browser.check_for_verification(page)
        before = len(seen)
        for hit in collect_video_links(page):
            seen.setdefault(hit.video_id, hit)
            if max_results and len(seen) >= max_results:
                browser.logger.info("keyword=%s reached search_max_results=%d", keyword, max_results)
                return list(seen.values())

        if scroll_round == max_scrolls:
            browser.logger.info("keyword=%s reached search_max_scrolls=%d hits=%d", keyword, max_scrolls, len(seen))
            return list(seen.values())

        state = _scroll_search_grid(page)
        if not state["found"]:
            debug = browser.save_debug(page, f"search-grid-{keyword}")
            browser.logger.warning("keyword=%s search grid missing; collected=%d debug=%s", keyword, len(seen), debug)
            return list(seen.values())

        page.wait_for_timeout(wait_ms)
        browser.check_for_verification(page)
        after_scroll = _search_grid_state(page)
        for hit in collect_video_links(page):
            seen.setdefault(hit.video_id, hit)
            if max_results and len(seen) >= max_results:
                browser.logger.info("keyword=%s reached search_max_results=%d", keyword, max_results)
                return list(seen.values())

        progressed = state["top"] != after_scroll["top"] or state["scrollHeight"] != after_scroll["scrollHeight"]
        if len(seen) == before and not progressed:
            stable_rounds += 1
        else:
            stable_rounds = 0
        browser.logger.info("keyword=%s scroll=%d hits=%d stable_rounds=%d", keyword, scroll_round + 1, len(seen), stable_rounds)
        if stable_rounds >= stable_limit:
            browser.logger.info("keyword=%s search exhausted after %d stable scrolls; hits=%d", keyword, stable_rounds, len(seen))
            return list(seen.values())

    return list(seen.values())


def search_keyword(browser: BrowserClient, keyword: str) -> list[SearchHit]:
    page = browser.open(search_url(keyword))
    try:
        return collect_scrolled_video_links(browser, page, keyword)
    finally:
        browser.close_page(page)
