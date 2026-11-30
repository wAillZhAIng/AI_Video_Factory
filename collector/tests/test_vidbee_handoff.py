from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from src.vidbee_handoff import VidBeeClient


class _Requester:
    def __init__(self, responses: dict[str, object]):
        self.responses = responses
        self.calls: list[tuple[str, str, dict | None, str | None]] = []

    def __call__(self, url: str, method: str, payload: dict | None, token: str | None, _timeout: float) -> dict:
        path = url.removeprefix("http://127.0.0.1:27100/automation/v1")
        self.calls.append((path, method, payload, token))
        response = self.responses[path]
        if isinstance(response, Exception):
            raise response
        return response  # type: ignore[return-value]


class VidBeeHandoffTest(unittest.TestCase):
    def _client(self, root: Path, requester: _Requester) -> VidBeeClient:
        descriptor = root / "automation.json"
        descriptor.write_text(json.dumps({"host": "127.0.0.1", "port": 27100}), encoding="utf-8")
        return VidBeeClient(descriptor, requester=requester)

    def test_queue_uses_loopback_api_and_forces_project_download_dir(self) -> None:
        responses = {
            "/health": {"ok": True},
            "/handshake": {"token": "memory-only-token", "expiresAt": 9_999_999_999_999},
            "/list": {"tasks": []},
            "/add": {"id": "task-1"},
        }
        requester = _Requester(responses)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = self._client(root, requester).queue_download(
                "https://www.tiktok.com/@creator/video/123?lang=en",
                "123",
                root / "downloads",
                "bestvideo+bestaudio/best",
                "auto",
                3,
                "Product 123",
            )

            expected_download_dir = str((root / "downloads").resolve())

        self.assertTrue(result.submitted)
        self.assertEqual(result.reason, "queued")
        self.assertEqual(result.task.task_id if result.task else "", "task-1")
        add = next(call for call in requester.calls if call[0] == "/add")
        self.assertEqual(add[2]["groupKey"], "tiktok-auto:123")
        self.assertEqual(add[2]["input"]["options"]["customDownloadPath"], expected_download_dir)
        self.assertEqual(add[2]["input"]["options"]["format"], "bestvideo+bestaudio/best")
        self.assertEqual(add[2]["input"]["options"]["origin"], "tiktok_auto")
        self.assertEqual(add[3], "memory-only-token")

    def test_existing_task_prevents_duplicate_add(self) -> None:
        responses = {
            "/health": {"ok": True},
            "/handshake": {"token": "memory-only-token", "expiresAt": 9_999_999_999_999},
            "/list": {"tasks": [{"task": {"id": "task-1", "status": "running"}}]},
        }
        requester = _Requester(responses)
        with tempfile.TemporaryDirectory() as tmp:
            result = self._client(Path(tmp), requester).queue_download(
                "https://www.tiktok.com/@creator/video/123", "123", Path(tmp) / "downloads", "best", "auto", 2
            )

        self.assertTrue(result.submitted)
        self.assertEqual(result.reason, "existing_task")
        self.assertEqual(result.task.status if result.task else "", "running")
        self.assertNotIn("/add", [call[0] for call in requester.calls])

    def test_lookup_reads_completed_file_from_task_output(self) -> None:
        responses = {
            "/health": {"ok": True},
            "/handshake": {"token": "memory-only-token", "expiresAt": 9_999_999_999_999},
            "/get": {"task": {"id": "task-1", "status": "completed", "output": {"filePath": "/tmp/video.mp4", "sha256": "abc"}}},
        }
        requester = _Requester(responses)
        with tempfile.TemporaryDirectory() as tmp:
            result = self._client(Path(tmp), requester).lookup_task("task-1")

        self.assertTrue(result.found)
        self.assertEqual(result.task.status if result.task else "", "completed")
        self.assertEqual(result.task.file_path if result.task else "", "/tmp/video.mp4")
        self.assertEqual(result.task.sha256 if result.task else "", "abc")

    def test_invalid_url_never_calls_vidbee(self) -> None:
        requester = _Requester({})
        with tempfile.TemporaryDirectory() as tmp:
            result = self._client(Path(tmp), requester).queue_download(
                "file:///tmp/video.mp4", "123", Path(tmp) / "downloads", "best", "auto", 2
            )

        self.assertFalse(result.submitted)
        self.assertEqual(result.reason, "invalid_url_or_video_id")
        self.assertEqual(requester.calls, [])


if __name__ == "__main__":
    unittest.main()
