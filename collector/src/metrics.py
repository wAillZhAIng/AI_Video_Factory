from __future__ import annotations

import re
import json
from dataclasses import dataclass
from typing import Any


_NUMBER = re.compile(r"^([0-9]+(?:[.,][0-9]+)?)\s*([kmb]|万|亿|千)?$", re.IGNORECASE)


def parse_metric(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("boolean is not a metric")
    if isinstance(value, (int, float)):
        return int(round(value))
    text = str(value).strip().replace("\u00a0", "").replace(" ", "")
    text = text.replace("，", ",")
    match = _NUMBER.match(text.replace(",", ""))
    if not match:
        raise ValueError(f"unsupported metric format: {value!r}")
    number = float(match.group(1).replace(",", "."))
    suffix = (match.group(2) or "").casefold()
    multiplier = {"k": 1_000, "m": 1_000_000, "b": 1_000_000_000, "万": 10_000, "亿": 100_000_000, "千": 1_000}.get(suffix, 1)
    return int(round(number * multiplier))


def like_view_ratio(likes: int, views: int) -> float:
    return likes / views if views else 0.0


def passes_gate(likes: int, views: int, min_views: int, min_ratio: float) -> bool:
    return views >= min_views and like_view_ratio(likes, views) >= min_ratio


@dataclass(frozen=True)
class MetricSnapshot:
    likes: int
    views: int
    source: str
    likes_raw: str = ""
    views_raw: str = ""
    evidence: str = ""


def _dom_likes(page: Any) -> tuple[int, str] | None:
    # These selectors were observed on the live TikTok landing page.
    loc = page.locator('[data-e2e="like-icon"]:visible')
    if loc.count():
        node = loc.first
        raw = (node.inner_text() or "").strip()
        if not raw:
            raw = (node.get_attribute("aria-label") or "").replace("点赞视频", "").split("个赞", 1)[0].strip()
        if raw:
            try:
                return parse_metric(raw), raw
            except ValueError:
                return None
    return None


def _json_stats(page: Any, video_id: str) -> tuple[int, int, str, str] | None:
    hydration = page.locator("#__UNIVERSAL_DATA_FOR_REHYDRATION__")
    if hydration.count():
        try:
            document = json.loads(hydration.first.text_content() or "{}")
            item = document["__DEFAULT_SCOPE__"]["webapp.video-detail"]["itemInfo"]["itemStruct"]
            if str(item.get("id")) == str(video_id):
                stats = item.get("stats") or item.get("statistics") or {}
                if stats.get("diggCount") is not None and stats.get("playCount") is not None:
                    return int(stats["diggCount"]), int(stats["playCount"]), str(stats["diggCount"]), str(stats["playCount"])
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            pass
    html = page.content()
    # The first occurrence is usually the canonical URL in <head>; the last
    # occurrence is the hydrated item object that contains stats.
    pos = html.rfind(video_id)
    if pos < 0:
        return None
    window = html[pos : pos + 120_000]
    match = re.search(r'"stats"\s*:\s*\{\s*"diggCount"\s*:\s*([0-9]+).*?"playCount"\s*:\s*([0-9]+)', window, re.S)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), match.group(1), match.group(2)


def read_metrics(page: Any, video_id: str) -> MetricSnapshot | None:
    dom = _dom_likes(page)
    stats = _json_stats(page, video_id)
    extension_loaded = bool(page.locator(".kol-extension-portal-wrap").count() or page.locator('img[src^="chrome-extension://penohjgblobinadflplocjekaclnoemh/"]').count())
    if dom and stats:
        likes, likes_raw = dom
        _, views, _, views_raw = stats
        source = "TikTok-dom+page-data"
        evidence = f"data-e2e=like-icon; extension_portal={extension_loaded}; video_id={video_id}; universal_data.stats"
        return MetricSnapshot(likes, views, source, likes_raw, views_raw, evidence)
    if stats:
        likes, views, likes_raw, views_raw = stats
        return MetricSnapshot(likes, views, "TikTok-page-data", likes_raw, views_raw, f"video_id={video_id}; stats.diggCount/stats.playCount")
    return None
