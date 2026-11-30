from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.downloader import DownloadQualityError, _page_candidates, download_video


class _Locator:
    def __init__(self, text: str = "", urls: list[str] | None = None):
        self._text = text
        self._urls = urls or []
        self.first = self

    def count(self) -> int:
        return 1

    def text_content(self) -> str:
        return self._text

    def evaluate_all(self, _script: str) -> list[str]:
        return self._urls


class _Page:
    url = "https://www.tiktok.com/@creator/video/123"

    def __init__(self, payload: dict):
        self._payload = json.dumps(payload)

    def locator(self, selector: str) -> _Locator:
        if selector == "#__UNIVERSAL_DATA_FOR_REHYDRATION__":
            return _Locator(self._payload)
        return _Locator(urls=["https://media.example/current-low"])

    def content(self) -> str:
        return ""


def _page() -> _Page:
    return _Page(
        {
            "__DEFAULT_SCOPE__": {
                "webapp.video-detail": {
                    "itemInfo": {
                        "itemStruct": {
                            "id": "123",
                            "video": {
                                "width": 720,
                                "height": 1280,
                                "downloadAddr": "https://media.example/watermarked-download",
                                "playAddr": "https://media.example/page-playback",
                                "bitrateInfo": [
                                    {
                                        "GearName": "normal_720_0",
                                        "Bitrate": 2_000_000,
                                        "PlayAddr": {"UrlList": ["https://media.example/highest-page-stream"]},
                                    }
                                ],
                            },
                        }
                    }
                }
            }
        }
    )


class DownloaderQualityTest(unittest.TestCase):
    def test_page_candidates_exclude_download_address_and_prefer_declared_bitrate(self) -> None:
        candidates = _page_candidates(_page(), "123")

        self.assertEqual(candidates[0].url, "https://media.example/highest-page-stream")
        self.assertNotIn("https://media.example/watermarked-download", {candidate.url for candidate in candidates})
        self.assertNotIn("https://media.example/current-low", {candidate.url for candidate in candidates})

    def test_declared_low_resolution_is_rejected_without_fetching(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch("src.downloader.urllib.request.urlopen") as urlopen:
            with self.assertRaises(DownloadQualityError) as raised:
                download_video(_page(), "123", Path(tmp), 1, 0, 0, 1, 1080, 1920, 0)

        self.assertIn("short_side>=1080", str(raised.exception))
        urlopen.assert_not_called()

    def test_low_quality_existing_file_is_marked_for_rejected_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "123.mp4"
            target.write_bytes(b"old-video")
            with patch("src.downloader.probe_video_quality", return_value={"width": 720, "height": 1280, "video_bitrate": 2_000_000}):
                with self.assertRaises(DownloadQualityError) as raised:
                    download_video(_page(), "123", Path(tmp), 1, 0, 0, 1, 1080, 1920, 0)

        self.assertEqual(raised.exception.stale_path, target)

    def test_legacy_high_quality_file_is_not_reused_without_source_policy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "123.mp4"
            target.write_bytes(b"old-video")
            with patch("src.downloader.probe_video_quality", return_value={"width": 1080, "height": 1920, "video_bitrate": 3_000_000}):
                with self.assertRaises(DownloadQualityError) as raised:
                    download_video(_page(), "123", Path(tmp), 1, 0, 0, 1, 1080, 1920, 0)

        self.assertEqual(raised.exception.stale_path, target)

    def test_truncated_existing_file_is_marked_for_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "123.mp4"
            target.write_bytes(b"")
            with self.assertRaises(DownloadQualityError) as raised:
                download_video(_page(), "123", Path(tmp), 1, 0, 0, 1, 1080, 1920, 0)

        self.assertEqual(raised.exception.stale_path, target)


if __name__ == "__main__":
    unittest.main()
