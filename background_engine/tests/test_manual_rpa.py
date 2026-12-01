import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from chatgpt_rpa import require_rpa
from shadowbot_chatgpt import main, next_request


class ManualQueueTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = Path(self.temporary.name)
        self.queue = self.project / "output" / "rpa_queue"
        self.queue.mkdir(parents=True)
        self.job = self.project / "output" / "country" / "keyword" / "video" / "images" / "BG01"
        self.job.mkdir(parents=True)
        self.execution_id = "0a" * 16
        self.identity = "1b" * 32
        self.request_path = self.job / "background_image_request.json"
        self.response_path = self.job / "rpa_response.json"
        self.request = {"action": "generate", "identity": self.identity,
                        "execution_id": self.execution_id, "instruction": "full prompt\nnegative prompt",
                        "chatgpt_url": "https://chatgpt.com/c/00000000-0000-0000-0000-000000000001", "response_path": str(self.response_path),
                        "download_dir": str(self.job), "timeout_s": 600}
        self.ticket = {"identity": self.identity, "execution_id": self.execution_id,
                       "request_path": str(self.request_path)}

    def write_json(self, path, payload):
        path.write_text(json.dumps(payload), encoding="utf-8")

    def enqueue(self):
        self.write_json(self.request_path, self.request)
        self.write_json(self.queue / (self.execution_id + ".json"), self.ticket)

    def test_empty_queue_returns_no_request(self):
        self.assertEqual(next_request(str(self.queue)), "")
        self.assertEqual(list(self.queue.iterdir()), [])

    def test_ticket_is_claimed_and_returned_only_once(self):
        self.enqueue()
        selected = next_request(str(self.queue))
        self.assertEqual(Path(selected).resolve(), self.request_path.resolve())
        self.assertTrue((self.queue / (self.execution_id + ".claim.json")).is_file())
        self.assertEqual(next_request(str(self.queue)), "")
        self.assertEqual(len(list(self.queue.glob("*.claim.json"))), 1)

    def test_existing_claim_is_never_restarted(self):
        self.enqueue()
        claim = self.queue / (self.execution_id + ".claim.json")
        self.write_json(claim, {**self.ticket, "status": "running"})
        previous = claim.read_bytes()
        self.assertEqual(next_request(str(self.queue)), "")
        self.assertEqual(claim.read_bytes(), previous)

    def test_two_workers_cannot_claim_same_ticket(self):
        self.enqueue()
        with ThreadPoolExecutor(max_workers=2) as pool:
            selected = list(pool.map(next_request, [str(self.queue), str(self.queue)]))
        self.assertEqual(sum(value == "" for value in selected), 1)
        self.assertEqual([Path(value).resolve() for value in selected if value], [self.request_path.resolve()])
        self.assertEqual(len(list(self.queue.glob("*.claim.json"))), 1)

    def test_completed_response_is_not_claimed_again(self):
        self.enqueue()
        self.write_json(self.response_path, {"identity": self.identity, "execution_id": self.execution_id,
                                            "status": "completed", "image": str(self.job / "background.png")})
        self.assertEqual(next_request(str(self.queue)), "")

    def test_failed_response_is_not_retried(self):
        self.enqueue()
        self.write_json(self.response_path, {"identity": self.identity, "execution_id": self.execution_id,
                                            "status": "failed", "error": "chatgpt_paste_verification_failed"})
        self.assertEqual(next_request(str(self.queue)), "")

    def test_ticket_and_request_identity_must_match(self):
        self.request["identity"] = "2c" * 32
        self.enqueue()
        with self.assertRaises(RuntimeError):
            next_request(str(self.queue))
        self.assertFalse((self.queue / (self.execution_id + ".claim.json")).exists())

    def test_ticket_and_request_execution_id_must_match(self):
        self.request["execution_id"] = "3d" * 16
        self.enqueue()
        with self.assertRaises(RuntimeError):
            next_request(str(self.queue))

    def test_missing_request_does_not_claim_ticket(self):
        self.write_json(self.queue / (self.execution_id + ".json"), self.ticket)
        with self.assertRaises(RuntimeError):
            next_request(str(self.queue))
        self.assertFalse((self.queue / (self.execution_id + ".claim.json")).exists())

    def test_request_outside_output_root_is_rejected(self):
        self.request_path = self.project / "outside_request.json"
        self.ticket["request_path"] = str(self.request_path)
        self.enqueue()
        with self.assertRaises(RuntimeError):
            next_request(str(self.queue))

    def test_request_symlink_outside_output_root_is_rejected(self):
        outside = self.project / "outside_request.json"
        self.write_json(outside, self.request)
        self.request_path.symlink_to(outside)
        self.write_json(self.queue / (self.execution_id + ".json"), self.ticket)
        with self.assertRaises(RuntimeError):
            next_request(str(self.queue))

    def test_download_directory_must_be_request_directory(self):
        self.request["download_dir"] = str(self.project / "output" / "another_job")
        self.enqueue()
        with self.assertRaises(RuntimeError):
            next_request(str(self.queue))

    def test_response_path_must_be_fixed_same_job_path(self):
        self.request["response_path"] = str(self.project / "output" / "another_job" / "rpa_response.json")
        self.enqueue()
        with self.assertRaises(RuntimeError):
            next_request(str(self.queue))

    def test_ticket_filename_must_match_execution_id(self):
        self.write_json(self.request_path, self.request)
        self.write_json(self.queue / (("ff" * 16) + ".json"), self.ticket)
        with self.assertRaises(RuntimeError):
            next_request(str(self.queue))

    def test_execution_id_requires_32_hex_characters(self):
        self.ticket["execution_id"] = "not-an-execution-id"
        self.enqueue()
        with self.assertRaises(RuntimeError):
            next_request(str(self.queue))

    def test_identity_requires_64_hex_characters(self):
        self.ticket["identity"] = "not-an-identity"
        self.enqueue()
        with self.assertRaises(RuntimeError):
            next_request(str(self.queue))

    def test_manual_preflight_has_no_cli_or_http_dependency(self):
        config = {"output_dir": str(self.queue.parent), "rpa_queue_dir": str(self.queue),
                  "rpa_chatgpt_url": self.request["chatgpt_url"]}
        with patch("urllib.request.urlopen", side_effect=AssertionError("manual preflight contacted HTTP")):
            require_rpa(config)
        self.assertTrue(self.queue.is_dir())

    def test_worker_probe_response_retains_execution_id(self):
        self.request["action"] = "probe"
        self.write_json(self.request_path, self.request)
        page = Mock()
        page.get_url.return_value = self.request["chatgpt_url"]
        page.execute_javascript.return_value = json.dumps({"url": self.request["chatgpt_url"], "editors": []})
        sdk = Mock()
        sdk.web.get.return_value = page
        with patch.dict("sys.modules", {"xbot": sdk}):
            main({"request_path": str(self.request_path)})
        response = json.loads(self.response_path.read_text(encoding="utf-8"))
        self.assertEqual(response["status"], "completed")
        self.assertEqual(response["identity"], self.identity)
        self.assertEqual(response["execution_id"], self.execution_id)


if __name__ == "__main__":
    unittest.main()
