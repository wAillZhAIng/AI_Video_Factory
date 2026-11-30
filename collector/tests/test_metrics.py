from __future__ import annotations

import unittest
from unittest.mock import patch

from src.metrics import _dom_likes, like_view_ratio, parse_metric, passes_gate, read_metrics


class _LikeNode:
    def inner_text(self) -> str:
        return "赞"

    def get_attribute(self, _name: str) -> str:
        return ""


class _LikeLocator:
    @property
    def first(self) -> _LikeNode:
        return _LikeNode()

    def count(self) -> int:
        return 1


class _LikePage:
    def locator(self, selector: str) -> _LikeLocator:
        assert selector == '[data-e2e="like-icon"]:visible'
        return _LikeLocator()


class MetricsTest(unittest.TestCase):
    def test_formats(self) -> None:
        self.assertEqual(parse_metric("100K"), 100000)
        self.assertEqual(parse_metric("1.2M"), 1200000)
        self.assertEqual(parse_metric("10万"), 100000)
        self.assertEqual(parse_metric("100,000"), 100000)
        self.assertEqual(parse_metric("1.5亿"), 150000000)

    def test_gate(self) -> None:
        self.assertAlmostEqual(like_view_ratio(1200, 100000), 0.012)
        self.assertTrue(passes_gate(1200, 100000, 100000, 0.012))
        self.assertFalse(passes_gate(1199, 100000, 100000, 0.012))
        self.assertFalse(passes_gate(2000, 99999, 100000, 0.012))

    def test_extension_presence_does_not_relabel_tiktok_numbers_as_extension_metrics(self) -> None:
        class PortalLocator:
            def count(self): return 1
        class Page:
            def locator(self, selector): return PortalLocator()
        with patch("src.metrics._dom_likes",return_value=(1200,"1.2K")), patch(
                "src.metrics._json_stats",return_value=(1200,100000,"1200","100000")):
            actual=read_metrics(Page(),"123")
        self.assertEqual((actual.likes,actual.views),(1200,100000))
        self.assertEqual(actual.source,"TikTok-dom+page-data")
        self.assertIn("extension_portal=True",actual.evidence)
        self.assertNotIn("darenjingling",actual.source)

    def test_non_numeric_like_button_text_falls_back_to_page_data(self) -> None:
        self.assertIsNone(_dom_likes(_LikePage()))


if __name__ == "__main__":
    unittest.main()
