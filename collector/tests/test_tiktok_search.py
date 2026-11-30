from __future__ import annotations

import unittest

from src.tiktok_search import collect_scrolled_video_links, search_url, video_id


class _Link:
    def __init__(self, href: str):
        self.href = href

    def get_attribute(self, name: str) -> str | None:
        return self.href if name == "href" else None


class _Links:
    def __init__(self, hrefs: list[str]):
        self.hrefs = hrefs

    def all(self) -> list[_Link]:
        return [_Link(href) for href in self.hrefs]


class _SearchPage:
    def __init__(self, batches: list[list[str]]):
        self.batches = batches
        self.index = 0
        self.waits: list[int] = []

    def locator(self, selector: str) -> _Links:
        if selector == 'a[href*="/video/"], a[href*="/photo/"]':
            return _Links(self.batches[self.index])
        raise AssertionError(selector)

    def content(self) -> str:
        return ""

    def evaluate(self, _expression: str):
        if "scrollBy" in _expression:
            top = self.index * 100
            self.index = min(self.index + 1, len(self.batches) - 1)
            return {"found": True, "top": top, "height": 1000, "scrollHeight": 2000 + top}
        top = self.index * 100
        return {"found": True, "top": top, "height": 1000, "scrollHeight": 2000 + top}

    def wait_for_timeout(self, milliseconds: int) -> None:
        self.waits.append(milliseconds)


class _Browser:
    def __init__(self):
        self.config = {
            "search_max_results": 0,
            "search_max_scrolls": 8,
            "search_scroll_wait_ms": 1,
            "search_stable_rounds": 2,
        }
        self.logger = _Logger()

    def check_for_verification(self, _page: _SearchPage) -> None:
        return None

    def save_debug(self, _page: _SearchPage, _name: str):
        raise AssertionError("search grid should be present")


class _Logger:
    def info(self, *_args, **_kwargs) -> None:
        return None

    def warning(self, *_args, **_kwargs) -> None:
        return None


class TikTokSearchTest(unittest.TestCase):
    def test_url_and_id(self) -> None:
        self.assertIn("q=car%20accessories", search_url("car accessories"))
        self.assertEqual(video_id("https://www.tiktok.com/@a/video/1234567890"), "1234567890")
        self.assertEqual(video_id("https://www.tiktok.com/@a/photo/1234567890?image_index=1"), "1234567890")

    def test_collects_new_videos_while_scrolling_and_stops_when_stable(self) -> None:
        page = _SearchPage(
            [
                ["/@a/video/1", "/@b/video/2"],
                ["/@a/video/1", "/@b/video/2", "/@c/photo/3"],
                ["/@a/video/1", "/@b/video/2", "/@c/photo/3"],
                ["/@a/video/1", "/@b/video/2", "/@c/photo/3"],
            ]
        )
        hits = collect_scrolled_video_links(_Browser(), page, "keyword")
        self.assertEqual([hit.video_id for hit in hits], ["1", "2", "3"])
        self.assertEqual(page.waits, [1, 1, 1, 1, 1])


if __name__ == "__main__":
    unittest.main()
