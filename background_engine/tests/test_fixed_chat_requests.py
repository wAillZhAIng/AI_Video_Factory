from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from chatgpt_rpa import prepare_background_image
from common import file_hash, save_json


class FixedChatRequestTests(unittest.TestCase):
    original_chat = "https://chatgpt.com/c/00000000-0000-0000-0000-000000000001"
    current_chat = "https://chatgpt.com/c/00000000-0000-0000-0000-000000000002"

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.output = Path(self.temporary.name).resolve() / "output"
        self.directory = self.output / "country" / "keyword" / "video" / "images" / "BG01"
        self.directory.mkdir(parents=True)
        self.queue = self.output / "rpa_queue"
        self.config = {"output_dir": str(self.output), "rpa_queue_dir": str(self.queue),
                       "rpa_app_id": "unit-rpa-app", "rpa_chatgpt_url": self.original_chat,
                       "rpa_manual_wait_s": 0}
        self.entry = {"country": "墨西哥", "keyword": "unit product"}
        self.job = {"prompt": "An empty room", "negative_prompt": "people, words"}
        self.media = {"width": 1080, "height": 1920}
        self.request_path = self.directory / "background_image_request.json"
        self.state_path = self.directory / "background_image.json"
        with patch("chatgpt_rpa.command", side_effect=AssertionError("fixture executed a command")), \
                patch("urllib.request.urlopen", side_effect=AssertionError("fixture sent an HTTP request")):
            with self.assertRaisesRegex(RuntimeError, "rpa_desktop_wait_timeout"):
                self.prepare()
        self.request = json.loads(self.request_path.read_text())
        self.state = json.loads(self.state_path.read_text())
        self.config["rpa_chatgpt_url"] = self.current_chat

    def snapshot(self):
        return {str(path.relative_to(self.output)): path.read_bytes()
                for path in self.output.rglob("*") if path.is_file()}

    def prepare(self):
        with redirect_stdout(StringIO()):
            return prepare_background_image(self.entry, self.job, self.directory, self.media, self.config)

    def test_pending_old_url_stops_without_rewriting_or_sending(self):
        for previous in (self.original_chat, "https://chatgpt.com/"):
            with self.subTest(previous=previous):
                self.request["chatgpt_url"] = previous
                save_json(self.request_path, self.request)
                before = self.snapshot()
                with patch("chatgpt_rpa.save_json", side_effect=AssertionError("pending request was rewritten")), \
                        patch("chatgpt_rpa.uuid.uuid4", side_effect=AssertionError("new execution was created")), \
                        patch("chatgpt_rpa.command", side_effect=AssertionError("a command was executed")), \
                        patch("urllib.request.urlopen", side_effect=AssertionError("an HTTP request was sent")):
                    with self.assertRaisesRegex(RuntimeError, "rpa_fixed_chat_changed_pending_request"):
                        self.prepare()
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(len(list(self.queue.glob("*.json"))), 1)

    def test_completed_old_url_background_is_reused_without_generation(self):
        image = self.directory / "background.png"
        image.write_bytes(b"saved canonical background fixture")
        expected_hash = file_hash(image)
        self.request["chatgpt_url"] = "https://chatgpt.com/"
        save_json(self.request_path, self.request)
        self.state.update(status="completed", image=str(image), image_sha256=expected_hash,
                          conversation_url=self.original_chat)
        save_json(self.state_path, self.state)
        before = self.snapshot()
        with patch("chatgpt_rpa.image_dimensions", return_value=(1080, 1920)) as dimensions, \
                patch("chatgpt_rpa.require_rpa", side_effect=AssertionError("cached image contacted RPA")), \
                patch("chatgpt_rpa.save_json", side_effect=AssertionError("cached image was rewritten")), \
                patch("chatgpt_rpa.uuid.uuid4", side_effect=AssertionError("new execution was created")), \
                patch("chatgpt_rpa.command", side_effect=AssertionError("a command was executed")), \
                patch("urllib.request.urlopen", side_effect=AssertionError("an HTTP request was sent")):
            cached, state = self.prepare()
        dimensions.assert_called_once_with(image)
        self.assertEqual(cached, image)
        self.assertEqual(state, self.state)
        self.assertEqual(file_hash(cached), expected_hash)
        self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
