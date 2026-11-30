import io
import json
import os
from contextlib import contextmanager
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from prompts import NEGATIVE_PREFIX, PROMPT_PREFIX, _contact_sheet, prepare_prompts


class PromptTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / "source.mp4"
        self.source.write_bytes(b"video-content")
        self.reference = self.root / "product.png"
        self.reference.write_bytes(b"product-content")
        self.sheet = self.root / "sheet.jpg"
        self.sheet.write_bytes(b"contact-sheet-content")
        self.upstream = self.root / "upstream.yaml"
        self.upstream.write_text(
            "product_match_api_base_url: https://vision.example/compatible-mode/v1\n"
            "product_match_api_model: test-vision-model\n"
            "product_match_api_key_env: TEST_VIDEO_AUTO_VISION_KEY\n"
            "product_match_api_timeout_s: 17\n", encoding="utf-8")
        self.entry = {"source_video": str(self.source), "reference_images": [str(self.reference)],
                      "context_id": "row-context", "country": "巴西", "keyword": "Product"}
        self.config = {
            "upstream_config": str(self.upstream),
            "prompt_api_base_url": "https://vision.example/compatible-mode/v1",
            "prompt_api_model": "test-vision-model",
            "prompt_api_key_env": "TEST_VIDEO_AUTO_VISION_KEY",
            "prompt_request_timeout_s": 17,
        }
        self.output = self.root / "jobs"
        self.environment = patch.dict(os.environ, {"TEST_VIDEO_AUTO_VISION_KEY": "test-value"})
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def _response(self, count=20):
        result = {"observations": {"product": "A red cylindrical bottle with a white logo.",
                                   "video": "A person holds the bottle near the lower center.",
                                   "lighting": "Soft side illumination from the left.", "uncertainties": ["Small text unreadable."]},
                  "jobs": [{"id": f"BG{index:02d}", "scene": f"Product-specific setting {index}",
                            "prompt": f"Setting {index}: distinct layout for the actual product. Match the observed left illumination.",
                            "negative_prompt": f"Exclude setting {index} foreground obstructions. No reflections of the product."}
                           for index in range(1, count + 1)]}
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps(result)}}]}).encode())

    def test_default_vision_fails_before_network_or_sampling_when_key_is_missing(self):
        with patch.dict(os.environ, {"TEST_VIDEO_AUTO_VISION_KEY": ""}), patch("prompts.urllib.request.urlopen") as request, patch("prompts._contact_sheet") as sample:
            with self.assertRaisesRegex(RuntimeError, "vision_prompt_api_key_missing:TEST_VIDEO_AUTO_VISION_KEY"):
                prepare_prompts(self.entry, self.output, self.config)
        request.assert_not_called()
        sample.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_studio_prompt_uses_managed_transport_and_keeps_key_out_of_receipt(self):
        secret = "managed-prompt-fixture-secret"
        response = json.loads(self._response().getvalue())
        response["reflected_secret"] = secret
        response_body = io.BytesIO(json.dumps(response).encode())
        read_body = response_body.read
        events = []

        @contextmanager
        def cloud_request_window():
            events.append("enter")
            try:
                yield
            finally:
                events.append("exit")

        def open_response(*args, **kwargs):
            events.append("open")
            return response_body

        def read_response():
            events.append("read")
            return read_body()

        config = {**self.config, "_studio_prompt_api": True, "prompt_api_key_env": "STUDIO_PROMPT_API_KEY",
                  "_studio_cloud_request_window": cloud_request_window,
                  "prompt_api_base_url": "https://studio.example/v1", "prompt_api_model": "studio-prompt"}
        with patch.dict(os.environ, {"STUDIO_PROMPT_API_KEY": secret}), patch(
            "prompts.urllib.request.build_opener"
        ) as opener, patch("prompts.urllib.request.urlopen") as legacy, patch(
            "prompts._contact_sheet", return_value=self.sheet
        ), patch.object(response_body, "read", side_effect=read_response):
            transport = opener.return_value.open
            transport.side_effect = open_response
            saved = prepare_prompts(self.entry, self.output, config)
        legacy.assert_not_called()
        self.assertEqual(events, ["enter", "open", "read", "exit"])
        self.assertIsNone(opener.call_args.args[0].redirect_request(None, None, 302, "", {}, "https://other.example"))
        self.assertIsNone(transport.call_args.kwargs["timeout"])
        request = transport.call_args.args[0]
        self.assertEqual(request.full_url, "https://studio.example/v1/chat/completions")
        self.assertEqual(request.get_header("Authorization"), f"Bearer {secret}")
        self.assertEqual(saved["model"], "studio-prompt")
        self.assertNotIn(secret, (self.output / "prompt_response.json").read_text())

    def test_one_request_contains_all_references_and_one_contact_sheet_then_is_cached(self):
        second = self.root / "other.png"
        second.write_bytes(b"second-product-view")
        self.entry["reference_images"].append(str(second))
        with patch("prompts.urllib.request.urlopen", return_value=self._response()) as request, patch("prompts._contact_sheet", return_value=self.sheet) as sample:
            saved = prepare_prompts(self.entry, self.output, self.config)
            with patch.dict(os.environ, {"TEST_VIDEO_AUTO_VISION_KEY": ""}):
                again = prepare_prompts(self.entry, self.output, self.config)
        self.assertEqual(again, saved)
        request.assert_called_once()
        sample.assert_called_once()
        self.assertEqual(request.call_args.kwargs["timeout"], 17)
        sent = request.call_args.args[0]
        payload = json.loads(sent.data)
        self.assertEqual(payload["model"], "test-vision-model")
        images = [part for part in payload["messages"][1]["content"] if part["type"] == "image_url"]
        self.assertEqual(len(images), 3)
        self.assertEqual(saved["method"], "vision_api")
        instruction = payload["messages"][1]["content"][0]["text"]
        self.assertIn("chosen specifically for this product", instruction)
        self.assertNotIn("scene_specifications", instruction)
        self.assertNotIn("home_vanity", instruction)
        self.assertIn("red cylindrical", saved["visual_observations"]["product"])
        self.assertEqual(len(saved["jobs"]), 20)
        self.assertEqual(len({job["prompt"] for job in saved["jobs"]}), 20)
        for path in self.output.glob("*.json"):
            self.assertNotIn("test-value", path.read_text())

    def test_network_timeout_never_silently_falls_back_or_automatically_retries(self):
        with patch("prompts.urllib.request.urlopen", side_effect=TimeoutError("sensitive response")) as request, patch("prompts._contact_sheet", return_value=self.sheet):
            with self.assertRaisesRegex(RuntimeError, "vision_prompt_api_failed:response_unknown:TimeoutError"):
                prepare_prompts(self.entry, self.output, self.config)
            with self.assertRaisesRegex(RuntimeError, "vision_prompt_request_not_retried"):
                prepare_prompts(self.entry, self.output, self.config)
        request.assert_called_once()
        self.assertFalse((self.output / "prompts.json").exists())
        state = (self.output / "prompt_request.json").read_text()
        self.assertNotIn("sensitive response", state)
        self.assertNotIn("test-value", state)

    def test_explicit_retry_is_once_and_preserves_previous_request_audit(self):
        responses = [TimeoutError("first response unknown"), self._response()]
        with patch("prompts.urllib.request.urlopen", side_effect=responses) as request, \
                patch("prompts._contact_sheet", return_value=self.sheet):
            with self.assertRaisesRegex(RuntimeError, "vision_prompt_api_failed:response_unknown"):
                prepare_prompts(self.entry, self.output, self.config)
            saved = prepare_prompts(self.entry, self.output, self.config, retry=True)
        self.assertEqual(len(saved["jobs"]), 20)
        self.assertEqual(request.call_count, 2)
        archived = json.loads((self.output / "prompt_request.attempt-001.json").read_text())
        current = json.loads((self.output / "prompt_request.json").read_text())
        self.assertEqual(archived["status"], "response_unknown")
        self.assertEqual(current["status"], "response_saved")
        self.assertEqual(current["attempt"], 2)
        self.assertEqual(current["retry_of"], "prompt_request.attempt-001.json")
        for path in self.output.glob("prompt_request*.json"):
            self.assertNotIn("test-value", path.read_text())

    def test_explicit_retry_rejects_changed_context_without_network(self):
        with patch("prompts.urllib.request.urlopen", side_effect=TimeoutError()) as request, \
                patch("prompts._contact_sheet", return_value=self.sheet):
            with self.assertRaisesRegex(RuntimeError, "vision_prompt_api_failed"):
                prepare_prompts(self.entry, self.output, self.config)
            changed = {**self.entry, "keyword": "Different Product"}
            with self.assertRaisesRegex(RuntimeError, "source_context_changed"):
                prepare_prompts(changed, self.output, self.config, retry=True)
        request.assert_called_once()
        self.assertFalse((self.output / "prompt_request.attempt-001.json").exists())

    def test_keyboard_interrupt_marks_request_unknown_for_diagnosis(self):
        with patch("prompts.urllib.request.urlopen", side_effect=KeyboardInterrupt), \
                patch("prompts._contact_sheet", return_value=self.sheet):
            with self.assertRaises(KeyboardInterrupt):
                prepare_prompts(self.entry, self.output, self.config)
        state = json.loads((self.output / "prompt_request.json").read_text())
        self.assertEqual(state["status"], "interrupted_unknown")
        self.assertEqual(state["error_type"], "KeyboardInterrupt")

    def test_invalid_scene_set_is_saved_for_inspection_without_paid_retry(self):
        with patch("prompts.urllib.request.urlopen", return_value=self._response(count=19)) as request, patch("prompts._contact_sheet", return_value=self.sheet):
            for _ in range(2):
                with self.assertRaisesRegex(RuntimeError, "vision_prompt_response_invalid"):
                    prepare_prompts(self.entry, self.output, self.config)
        request.assert_called_once()
        self.assertTrue((self.output / "prompt_response.json").is_file())
        self.assertFalse((self.output / "prompts.json").exists())

    def test_duplicate_model_negatives_are_repaired_locally_from_cached_response(self):
        response = json.loads(self._response().getvalue())
        data = json.loads(response["choices"][0]["message"]["content"])
        for job in data["jobs"]:
            job["negative_prompt"] = "No foreground obstruction or product reflection."
        response["choices"][0]["message"]["content"] = json.dumps(data)
        with patch("prompts.urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())) as request, \
                patch("prompts._contact_sheet", return_value=self.sheet):
            saved = prepare_prompts(self.entry, self.output, self.config)
            (self.output / "prompts.json").unlink()
            restored = prepare_prompts(self.entry, self.output, {**self.config, "prompt_api_key": ""})
        request.assert_called_once()
        self.assertEqual(saved, restored)
        self.assertEqual(len({job["negative_prompt"] for job in saved["jobs"]}), 20)
        for job in saved["jobs"]:
            self.assertIn(job["scene"], job["negative_prompt"])
            self.assertLessEqual(len(job["negative_prompt"]), 500)
        raw = json.loads((self.output / "prompt_response.json").read_text())
        raw_jobs = json.loads(raw["response"]["choices"][0]["message"]["content"])["jobs"]
        self.assertEqual(len({job["negative_prompt"] for job in raw_jobs}), 1)

    def test_saved_response_recovers_after_interrupted_final_save_without_request(self):
        with patch("prompts.urllib.request.urlopen", return_value=self._response()), patch("prompts._contact_sheet", return_value=self.sheet):
            original = prepare_prompts(self.entry, self.output, self.config)
        (self.output / "prompts.json").unlink()
        with patch("prompts.urllib.request.urlopen") as request, patch.dict(os.environ, {"TEST_VIDEO_AUTO_VISION_KEY": ""}):
            restored = prepare_prompts(self.entry, self.output, self.config)
        self.assertEqual(restored, original)
        request.assert_not_called()

    def test_changed_image_or_backend_preserves_existing_prompts(self):
        local_config = {"prompt_backend": "local_templates"}
        original = prepare_prompts(self.entry, self.output, local_config)
        with patch("prompts.urllib.request.urlopen") as request:
            with self.assertRaisesRegex(RuntimeError, "source_context_changed"):
                prepare_prompts(self.entry, self.output, self.config)
            self.reference.write_bytes(b"changed-product-image")
            with self.assertRaisesRegex(RuntimeError, "source_context_changed"):
                prepare_prompts(self.entry, self.output, local_config)
        request.assert_not_called()
        self.assertEqual(json.loads((self.output / "prompts.json").read_text()), original)

    def test_local_templates_are_only_used_when_explicitly_selected(self):
        with patch("prompts.urllib.request.urlopen") as request, patch("prompts._contact_sheet") as sample:
            saved = prepare_prompts(self.entry, self.output, {"prompt_backend": "local_templates"})
        self.assertEqual(saved["method"], "local_templates_no_visual_interpretation")
        self.assertEqual(len(saved["jobs"]), 20)
        request.assert_not_called()
        sample.assert_not_called()

    def test_sampling_requests_nine_uniform_frames_in_one_sheet(self):
        def render(args):
            Path(args[-1]).write_bytes(b"contact-sheet")
            return ""
        with patch("prompts.probe", return_value={"duration": 18}), patch("prompts.command", side_effect=render) as run:
            sheet = _contact_sheet(self.source, self.output)
        self.assertEqual(sheet.name, "prompt_contact_sheet.jpg")
        filters = run.call_args.args[0][run.call_args.args[0].index("-vf") + 1]
        self.assertIn("fps=0.500000000000", filters)
        self.assertIn("tile=3x3:nb_frames=9", filters)

    def test_project_yaml_overrides_all_api_fields_without_upstream_file(self):
        config = {"upstream_config": str(self.root / "missing.yaml"),
                  "prompt_api_base_url": "https://new-vision.example/v1/chat/completions",
                  "prompt_api_model": "new-model", "prompt_api_key_env": "TEST_VIDEO_AUTO_VISION_KEY",
                  "prompt_request_timeout_s": 25, "prompt_sample_frames": 12, "prompt_sample_width": 512,
                  "prompt_scene_guidance": "Use outdoor travel settings appropriate for the product.",
                  "prompt_negative_guidance": "visible travel brand logos", "prompt_temperature": 0.7}
        with patch("prompts.urllib.request.urlopen", return_value=self._response()) as request, patch("prompts._contact_sheet", return_value=self.sheet) as sample:
            saved = prepare_prompts(self.entry, self.output, config)
        sent = request.call_args.args[0]
        payload = json.loads(sent.data)
        self.assertEqual(sent.full_url, config["prompt_api_base_url"])
        self.assertEqual(payload["model"], "new-model")
        self.assertEqual(payload["temperature"], 0.7)
        self.assertEqual(request.call_args.kwargs["timeout"], 25)
        sample.assert_called_once_with(self.source, self.output, 12, 512)
        self.assertIn(config["prompt_scene_guidance"], payload["messages"][1]["content"][0]["text"])
        self.assertIn("12 chronological", payload["messages"][1]["content"][-2]["text"])
        self.assertTrue(all("visible travel brand logos" in job["negative_prompt"] for job in saved["jobs"]))
        self.assertEqual(saved["identity"]["planning_options"]["sample_frames"], 12)

    def test_changed_creative_or_sampling_settings_preserve_paid_result(self):
        with patch("prompts.urllib.request.urlopen", return_value=self._response()) as request, patch("prompts._contact_sheet", return_value=self.sheet):
            original = prepare_prompts(self.entry, self.output, self.config)
            for changes in ({"prompt_scene_guidance": "travel"}, {"prompt_negative_guidance": "trees"},
                            {"prompt_sample_frames": 12}, {"prompt_api_model": "different-model"}):
                with self.assertRaisesRegex(RuntimeError, "source_context_changed"):
                    prepare_prompts(self.entry, self.output, {**self.config, **changes})
        request.assert_called_once()
        self.assertEqual(json.loads((self.output / "prompts.json").read_text()), original)

    def test_response_order_uses_ids_and_rejects_duplicate_scene_names(self):
        response = json.loads(self._response().getvalue())
        data = json.loads(response["choices"][0]["message"]["content"])
        data["jobs"].reverse()
        response["choices"][0]["message"]["content"] = json.dumps(data)
        with patch("prompts.urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())), patch("prompts._contact_sheet", return_value=self.sheet):
            saved = prepare_prompts(self.entry, self.output, self.config)
        self.assertEqual([job["id"] for job in saved["jobs"]], [f"BG{index:02d}" for index in range(1, 21)])
        self.assertEqual(saved["jobs"][0]["scene"], "Product-specific setting 1")
        data["jobs"][1]["scene"] = data["jobs"][0]["scene"]
        response["choices"][0]["message"]["content"] = json.dumps(data)
        with patch("prompts.urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())), patch("prompts._contact_sheet", return_value=self.sheet):
            with self.assertRaisesRegex(RuntimeError, "vision_prompt_response_invalid"):
                prepare_prompts(self.entry, self.root / "duplicate-scenes", self.config)

    def test_sampling_supports_configured_non_square_frame_count(self):
        def render(args):
            Path(args[-1]).write_bytes(b"contact-sheet")
            return ""
        with patch("prompts.probe", return_value={"duration": 20}), patch("prompts.command", side_effect=render) as run:
            _contact_sheet(self.source, self.output, 10, 512)
        filters = run.call_args.args[0][run.call_args.args[0].index("-vf") + 1]
        self.assertIn("fps=0.500000000000", filters)
        self.assertIn("scale=512:-2", filters)
        self.assertIn("tile=4x3:nb_frames=10", filters)

    def test_invalid_sampling_fails_before_paid_request(self):
        with patch("prompts.urllib.request.urlopen") as request, patch("prompts._contact_sheet") as sample:
            with self.assertRaisesRegex(RuntimeError, "prompt_sample_frames_and_width_must_be_positive"):
                prepare_prompts(self.entry, self.output, {**self.config, "prompt_sample_frames": 0})
        request.assert_not_called()
        sample.assert_not_called()

    def test_inline_yaml_key_takes_precedence_without_entering_cache(self):
        config = {**self.config, "prompt_api_key": "inline-test-secret"}
        with patch("prompts.urllib.request.urlopen", return_value=self._response()) as request, patch("prompts._contact_sheet", return_value=self.sheet):
            original = prepare_prompts(self.entry, self.output, config)
            cached = prepare_prompts(self.entry, self.output, {**config, "prompt_api_key": "rotated-secret"})
        request.assert_called_once()
        self.assertEqual(request.call_args.args[0].get_header("Authorization"), "Bearer inline-test-secret")
        self.assertEqual(cached, original)
        for path in self.output.glob("*.json"):
            self.assertNotIn("inline-test-secret", path.read_text())
            self.assertNotIn("rotated-secret", path.read_text())

    def test_overlong_model_output_is_preserved_not_truncated_or_retried(self):
        for key, length in (("prompt", 5000), ("negative_prompt", 500)):
            response = json.loads(self._response().getvalue())
            data = json.loads(response["choices"][0]["message"]["content"])
            data["jobs"][0][key] = "x" * length
            response["choices"][0]["message"]["content"] = json.dumps(data)
            directory = self.root / key
            with patch("prompts.urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())) as request, patch("prompts._contact_sheet", return_value=self.sheet):
                for _ in range(2):
                    with self.assertRaisesRegex(RuntimeError, "vision_prompt_length_exceeded:BG01"):
                        prepare_prompts(self.entry, directory, self.config)
            request.assert_called_once()
            self.assertFalse((directory / "prompts.json").exists())
            stored = json.loads((directory / "prompt_response.json").read_text())
            self.assertEqual(json.loads(stored["response"]["choices"][0]["message"]["content"])["jobs"][0][key], "x" * length)

    def test_exact_limit_includes_application_guards_and_configured_exclusions(self):
        response = json.loads(self._response().getvalue())
        data = json.loads(response["choices"][0]["message"]["content"])
        guidance = "unwanted visible signs"
        data["jobs"][0]["prompt"] = "p" * (5000 - len(PROMPT_PREFIX))
        data["jobs"][0]["negative_prompt"] = "n" * (500 - len(NEGATIVE_PREFIX) - len(guidance) - 4)
        response["choices"][0]["message"]["content"] = json.dumps(data)
        with patch("prompts.urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())) as request, patch("prompts._contact_sheet", return_value=self.sheet):
            saved = prepare_prompts(self.entry, self.output, {**self.config, "prompt_negative_guidance": guidance})
        self.assertEqual(len(saved["jobs"][0]["prompt"]), 5000)
        self.assertEqual(len(saved["jobs"][0]["negative_prompt"]), 500)
        self.assertTrue(saved["jobs"][0]["negative_prompt"].startswith("altered product identity"))
        self.assertIn("no longer than", json.loads(request.call_args.args[0].data)["messages"][1]["content"][0]["text"])

    def test_impossible_limit_stops_before_sampling_and_paid_api(self):
        with patch("prompts.urllib.request.urlopen") as request, patch("prompts._contact_sheet") as sample:
            with self.assertRaisesRegex(RuntimeError, "prompt_guidance_exceeds_configured_character_limit"):
                prepare_prompts(self.entry, self.output, {**self.config, "negative_prompt_max_chars": 100})
        request.assert_not_called()
        sample.assert_not_called()


if __name__ == "__main__":
    unittest.main()
