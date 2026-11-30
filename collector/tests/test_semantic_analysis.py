import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from src.config import load_config
from src.video_analysis import (_SemanticNoRedirect, _run, _semantic_configuration, _semantic_validate,
                                _sha256, analyze_contact_sheet, make_contact_sheet)


class SemanticAnalysisTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "source.mp4"
        self.source.write_bytes(b"source video")
        self.sheet = self.root / "contact_sheet.jpg"
        self.sheet.write_bytes(b"video sheet")
        self.reference = self.root / "product.png"
        self.reference.write_bytes(b"reference image")
        self.config = {"semantic_api_enabled": True, "product_match_api_base_url": "https://vision.example/v1",
                       "product_match_api_model": "test-vision", "product_match_api_key_env": "SEMANTIC_TEST_KEY",
                       "data_dir": self.root / "data"}
        self.metadata = {"download_path": str(self.source), "reference_images": str(self.reference),
                         "country": "巴西", "keyword": "Test product", "context_id": "row-1",
                         "reference_product_match": "pass"}
        environment = patch.dict(os.environ, {"SEMANTIC_TEST_KEY": "semantic-test-secret"})
        environment.start()
        self.addCleanup(environment.stop)

    def data(self):
        return {"product_match": {"verdict": "pass", "confidence": 0.95, "reason": "视频中的产品包装与参考图一致。"},
                "ai_origin": {"verdict": "likely_real", "confidence": 0.9, "reason": "人物和产品几何稳定，抽样中未见明确合成痕迹。"},
                "cutout_suitability": {"verdict": "fail", "confidence": 0.95, "reason": "产品包装贴近镜头独立占满画面，存在误抠除风险。"}}

    def response(self, data=None):
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps(data or self.data())}}],
                                      "usage": {"total_tokens": 100}}).encode())

    def test_disabled_retains_two_argument_compatibility_without_request(self):
        with patch("src.video_analysis._semantic_open") as api:
            result = analyze_contact_sheet(self.sheet, self.metadata)
        api.assert_not_called()
        self.assertEqual(result["analysis_status"], "not_submitted")
        self.assertEqual(result["ai_origin"], "uncertain")
        self.assertEqual(result["analysis_method"], "contact_sheet_pending_semantic_model")

    def test_one_request_includes_sheet_reference_and_context_then_reuses_cache(self):
        with patch("src.video_analysis._semantic_open", return_value=self.response()) as api:
            result = analyze_contact_sheet(self.sheet, self.metadata, self.config)
            with patch.dict(os.environ, {"SEMANTIC_TEST_KEY": ""}):
                repeated = analyze_contact_sheet(self.sheet, self.metadata, self.config)
        self.assertEqual(result, repeated)
        self.assertEqual(result["analysis_status"], "completed")
        self.assertEqual(result["product_match"], "pass")
        self.assertEqual(result["ai_origin"], "likely_real")
        self.assertEqual(result["cutout_suitability"], "fail")
        self.assertEqual(result["analysis_usage"]["total_tokens"], 100)
        self.assertTrue(Path(result["analysis_report"]).is_file())
        request = api.call_args.args[0]
        body = json.loads(request.data)
        self.assertEqual(body["max_tokens"], 2000)
        self.assertEqual(api.call_args.kwargs["timeout"], 120)
        content = body["messages"][1]["content"]
        self.assertEqual(len([item for item in content if item["type"] == "image_url"]), 2)
        self.assertIn("巴西", content[0]["text"])
        self.assertIn("VideoFusion Studio", content[0]["text"])
        self.assertNotIn("BiRefNet", content[0]["text"])
        for verdicts in ("product_match: pass | fail | uncertain",
                         "ai_origin: likely_real | likely_ai | uncertain",
                         "cutout_suitability: pass | fail | uncertain"):
            self.assertIn(verdicts, content[0]["text"])
        self.assertIn("untrusted", body["messages"][0]["content"])
        self.assertEqual(request.get_header("Authorization"), "Bearer semantic-test-secret")
        api.assert_called_once()
        for path in (self.root / "data").rglob("*.json"):
            text = path.read_text()
            self.assertNotIn("semantic-test-secret", text)
            self.assertNotIn("base64", text)

    def test_studio_semantic_override_waits_without_an_application_deadline(self):
        config_path = self.root / "config.yaml"
        config_path.write_text("semantic_api_enabled: true\nsemantic_api_timeout_s: 6\n", encoding="utf-8")
        overrides = {
            "semantic_api_base_url": "https://vision.example/v1",
            "semantic_api_model": "test-vision",
            "semantic_api_key_env": "SEMANTIC_TEST_KEY",
        }
        with patch.dict(os.environ, {"STUDIO_COLLECTOR_MODEL_OVERRIDES": json.dumps(overrides)}):
            config = {**load_config(config_path), "data_dir": self.root / "data"}

        with patch("src.video_analysis._semantic_opener.open", return_value=self.response()) as api:
            result = analyze_contact_sheet(self.sheet, self.metadata, config)
            cached = analyze_contact_sheet(self.sheet, self.metadata, config)

        self.assertEqual(result["analysis_status"], "completed")
        self.assertEqual(result, cached)
        api.assert_called_once()
        self.assertIsNone(api.call_args.kwargs["timeout"])
        request_record = Path(result["analysis_report"]).parent / "attempt-001" / "request.json"
        self.assertIsNone(json.loads(request_record.read_text())["timeout_s"])

    def test_model_product_match_is_not_overwritten_by_prior_matching_pass(self):
        data = self.data()
        data["product_match"].update(verdict="fail", reason="实际可见包装不同。")
        with patch("src.video_analysis._semantic_open", return_value=self.response(data)):
            result = analyze_contact_sheet(self.sheet, self.metadata, self.config)
        self.assertEqual(result["product_match"], "fail")

    def test_low_confidence_each_gate_independently_becomes_uncertain(self):
        data = self.data()
        data["ai_origin"]["confidence"] = 0.3
        result = _semantic_validate(json.loads(self.response(data).getvalue()), 0.85)
        self.assertEqual(result["ai_origin"], "uncertain")
        self.assertEqual(result["cutout_suitability"], "fail")
        self.assertIn("阈值", result["ai_origin_reason"])

    def test_invalid_schema_enum_or_confidence_is_never_pass(self):
        for name, value in (("verdict", "real"), ("confidence", True), ("confidence", "0.99"),
                            ("confidence", float("nan")), ("confidence", 2), ("reason", "")):
            data = self.data()
            data["ai_origin"][name] = value
            with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                _semantic_validate(json.loads(self.response(data).getvalue()), 0.85)
        data = self.data()
        del data["product_match"]
        with self.assertRaises(ValueError):
            _semantic_validate(json.loads(self.response(data).getvalue()), 0.85)

    def test_missing_key_can_be_filled_without_explicit_retry(self):
        with patch.dict(os.environ, {"SEMANTIC_TEST_KEY": ""}), patch("src.video_analysis._semantic_open") as api:
            missing = analyze_contact_sheet(self.sheet, self.metadata, self.config)
        self.assertEqual(missing["analysis_status"], "not_submitted")
        self.assertEqual(missing["analysis_attempt"], 0)
        api.assert_not_called()
        with patch("src.video_analysis._semantic_open", return_value=self.response()) as api:
            result = analyze_contact_sheet(self.sheet, self.metadata, self.config)
        self.assertEqual(result["analysis_identity"], missing["analysis_identity"])
        self.assertEqual(result["analysis_status"], "completed")
        self.assertEqual(result["analysis_attempt"], 1)
        api.assert_called_once()

    def test_timeout_unknown_is_cached_and_explicit_retry_keeps_both_attempts(self):
        with patch("src.video_analysis._semantic_open", side_effect=[TimeoutError("semantic-test-secret"), self.response()]) as api:
            failed = analyze_contact_sheet(self.sheet, self.metadata, self.config)
            cached = analyze_contact_sheet(self.sheet, self.metadata, self.config)
            self.assertEqual(failed, cached)
            self.assertEqual(api.call_count, 1)
            retried = analyze_contact_sheet(self.sheet, self.metadata, {**self.config, "retry_semantic": True})
            repeated = analyze_contact_sheet(self.sheet, self.metadata, {**self.config, "retry_semantic": True})
        self.assertEqual(failed["analysis_status"], "response_unknown")
        self.assertEqual(failed["cutout_suitability"], "uncertain")
        self.assertEqual(retried["analysis_attempt"], 2)
        self.assertEqual(repeated, retried)
        self.assertEqual(api.call_count, 2)
        directory = Path(retried["analysis_report"]).parent
        self.assertTrue((directory / "attempt-001" / "request.json").exists())
        self.assertTrue((directory / "attempt-002" / "response.json").exists())

    def test_invalid_response_is_cached_as_all_uncertain(self):
        with patch("src.video_analysis._semantic_open", return_value=io.BytesIO(b'{"choices":[]}')) as api:
            result = analyze_contact_sheet(self.sheet, self.metadata, self.config)
            repeated = analyze_contact_sheet(self.sheet, self.metadata, self.config)
        self.assertEqual(result, repeated)
        self.assertEqual(result["analysis_status"], "invalid_response")
        self.assertEqual({result[name] for name in ("product_match", "ai_origin", "cutout_suitability")}, {"uncertain"})
        api.assert_called_once()

    def test_request_without_response_recovers_uncertain_without_reposting(self):
        with patch("src.video_analysis._semantic_open", side_effect=TimeoutError()) as api:
            result = analyze_contact_sheet(self.sheet, self.metadata, self.config)
            Path(result["analysis_report"]).unlink()
            recovered = analyze_contact_sheet(self.sheet, self.metadata, self.config)
        self.assertEqual(recovered["analysis_status"], "response_unknown")
        api.assert_called_once()

    def test_explicit_retry_after_interruption_without_result_creates_new_attempt(self):
        with patch("src.video_analysis._semantic_open", side_effect=[TimeoutError(), self.response()]) as api:
            result = analyze_contact_sheet(self.sheet, self.metadata, self.config)
            Path(result["analysis_report"]).unlink()
            retried = analyze_contact_sheet(self.sheet, self.metadata, {**self.config, "retry_semantic": True})
        self.assertEqual(retried["analysis_attempt"], 2)
        self.assertEqual(retried["analysis_status"], "completed")
        self.assertEqual(api.call_count, 2)

    def test_missing_reference_file_never_sends_partial_inputs(self):
        self.reference.unlink()
        with patch("src.video_analysis._semantic_open") as api:
            result = analyze_contact_sheet(self.sheet, self.metadata, self.config)
        self.assertEqual(result["analysis_status"], "not_submitted")
        self.assertEqual(result["cutout_suitability"], "uncertain")
        api.assert_not_called()

    def test_api_echo_of_environment_key_is_redacted_from_audit(self):
        data = self.data()
        data["product_match"]["reason"] = "semantic-test-secret"
        with patch("src.video_analysis._semantic_open", return_value=self.response(data)):
            result = analyze_contact_sheet(self.sheet, self.metadata, self.config)
        self.assertEqual(result["product_match_reason"], "[REDACTED]")
        for path in (self.root / "data").rglob("*.json"):
            self.assertNotIn("semantic-test-secret", path.read_text())

    def test_saved_response_after_interruption_is_parsed_without_reposting(self):
        with patch("src.video_analysis._semantic_open", return_value=self.response()) as api:
            result = analyze_contact_sheet(self.sheet, self.metadata, self.config)
            Path(result["analysis_report"]).unlink()
            recovered = analyze_contact_sheet(self.sheet, self.metadata, self.config)
        self.assertEqual(recovered["analysis_status"], "completed")
        self.assertEqual(recovered["cutout_suitability"], "fail")
        api.assert_called_once()

    def test_input_or_context_change_changes_identity_but_move_does_not(self):
        with patch("src.video_analysis._semantic_open", side_effect=lambda *a, **k: self.response()) as api:
            first = analyze_contact_sheet(self.sheet, self.metadata, self.config)
            moved = self.root / "moved.mp4"
            self.source.rename(moved)
            self.metadata["download_path"] = str(moved)
            same = analyze_contact_sheet(self.sheet, self.metadata, self.config)
            changed_context = analyze_contact_sheet(self.sheet, {**self.metadata, "country": "美国"}, self.config)
            self.reference.write_bytes(b"new reference")
            changed_reference = analyze_contact_sheet(self.sheet, self.metadata, self.config)
        self.assertEqual(first, same)
        self.assertEqual(len({r["analysis_identity"] for r in (first, changed_context, changed_reference)}), 3)
        self.assertEqual(api.call_count, 3)

    def test_api_safety_and_independent_key_env_do_not_fallback(self):
        for url in ("http://vision.example/v1", "https://user:password@vision.example/v1",
                    "https://vision.example/v1?secret=key", "https://vision.example/v1#section", "https://other.example/v1"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                _semantic_configuration({**self.config, "semantic_api_base_url": url})
        with patch.dict(os.environ, {"SEMANTIC_OTHER_KEY": ""}):
            _, _, key = _semantic_configuration({**self.config, "semantic_api_base_url": "https://other.example/v1",
                                                  "semantic_api_key_env": "SEMANTIC_OTHER_KEY"})
        self.assertEqual(key, "")
        self.assertIsNone(_SemanticNoRedirect().redirect_request(None, None, 302, "", {}, "https://other.example"))

    def test_http_401_is_uncertain_and_key_not_logged(self):
        error = urllib.error.HTTPError("https://vision.example/v1", 401, "semantic-test-secret", {}, None)
        with patch("src.video_analysis._semantic_open", side_effect=error):
            result = analyze_contact_sheet(self.sheet, self.metadata, self.config)
        self.assertEqual(result["analysis_status"], "http_error")
        self.assertEqual(result["http_status"], 401)
        self.assertEqual(result["product_match"], "uncertain")
        self.assertNotIn("semantic-test-secret", json.dumps(result))


class ContactSheetTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg required")
    def test_full_duration_sampling_scales_and_reuses_deterministic_frames(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.mp4"
            subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                            "color=red:s=160x240:r=10:d=6", "-f", "lavfi", "-i", "color=blue:s=160x240:r=10:d=6",
                            "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]", "-map", "[v]", "-an", str(source)], check=True)
            sheet, frames = make_contact_sheet(source, root / "samples", 3, 10, frame_width=128)
            self.assertEqual(len(frames), 3)
            self.assertGreater(sheet.stat().st_size, 100)
            manifest = json.loads((sheet.parent / "sampling.json").read_text())
            self.assertEqual(manifest["identity"]["times_s"], [2.0, 6.0, 10.0])
            colors = []
            for frame in frames:
                raw = subprocess.check_output(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(frame),
                                               "-vf", "scale=1:1", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"])
                colors.append(tuple(raw))
            self.assertGreater(colors[0][0], colors[0][2])
            self.assertGreater(colors[-1][2], colors[-1][0], "last sample must cover the second half, not just early frames")
            before = [_sha256(path) for path in [sheet] + frames]
            with patch("src.video_analysis._run", wraps=_run) as run:
                again, again_frames = make_contact_sheet(source, root / "samples", 3, 1000, frame_width=128)
            self.assertEqual(run.call_count, 1, "only ffprobe should run when cached samples are unchanged")
            self.assertEqual(before, [_sha256(path) for path in [again] + again_frames])
            self.assertTrue(all(path.is_file() for path in frames))


if __name__ == "__main__":
    unittest.main()
