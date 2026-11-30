import hashlib
import json
import sys
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch
from urllib.request import Request

from app.integrations.external_budget import ExternalBudgetExceeded
from app.integrations.legacy.collector_worker import (
    LEGACY_PRODUCT_RESPONSE_GUIDANCE, PRESENCE_GUIDANCE, PRESENCE_PROTOCOL, PRESENCE_RESPONSE_GUIDANCE, detection_resume_ready,
    execute, factory_paid_requests, presence_from_receipt, regate_cached_row, reused_metrics, single_task_pipeline,
)
from app.integrations.production_rules import factory_rule_snapshot


RULES = {"min_views": 100, "min_likes": 1, "product_match_min_confidence": .85,
         "overlay_requirement": "absent", "watermark_requirement": "absent", "subtitle_requirement": "absent"}


class PresenceRequestTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.image = self.root / "video-preview.png"
        self.image.write_bytes(b"unit-frame")
        self.sent = []
        self.identity_intro = (
            "Compare the exact product identity in the reference product photos with the product visible in the TikTok video frames. "
            "The search keyword is: 'unit-product'. Ignore background objects, generic category similarity, and packaging angle differences. "
        )
        self.identity_pass_rule = "Use pass only when the same product or unmistakably identical packaging/brand is visible."
        self.user_content = [
            {"type": "text", "text": self.identity_intro +
                'Return JSON only: {"product_match": "pass"|"fail"|"uncertain", "confidence": 0.0-1.0, "reason": "short evidence"}. ' +
                self.identity_pass_rule},
            {"type": "text", "text": "Reference product photo: unit-reference.png"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,dW5pdC1yZWZlcmVuY2U="}},
            {"type": "text", "text": "TikTok video frame: unit-preview.png"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,dW5pdC1wcmV2aWV3"}},
        ]
        self.reply = {"product_match": "pass", "confidence": .99, "reason": "unit matching product",
            **{key: {"detected": False, "confidence": .99, "reason": "unit sampled-frame evidence"}
               for key in ("overlay", "watermark", "subtitle")}}
        self.legacy, self.analysis = ModuleType("src.pipeline"), ModuleType("src.video_analysis")
        self.analysis._api_configuration = lambda _config: ("https://unit.invalid/chat/completions", "unit-model", "unit-key", 5)
        self.analysis._semantic_open = lambda *_args, **_kwargs: self.fail("must not add semantic request")
        self.analysis.urllib = SimpleNamespace(request=SimpleNamespace(urlopen=self.transport))
        def match(_keyword, _references, _previews, config):
            request = Request("https://unit.invalid/chat/completions", data=json.dumps({"model": "unit-model", "response_format": {"type": "json_object"}, "messages": [
                {"role": "system", "content": "unit identity reviewer"}, {"role": "user", "content": self.user_content}]}).encode(),
                headers={"Authorization": "Bearer unit-key", "Cookie": "session=unit-cookie"})
            with self.analysis.urllib.request.urlopen(request, timeout=5) as incoming:
                payload = json.loads(incoming.read())
            value = json.loads(payload["choices"][0]["message"]["content"])
            return {"product_match": value["product_match"], "reference_product_match": value["product_match"],
                "reference_product_confidence": value["confidence"], "reference_product_match_reason": value["reason"]}
        self.legacy.match_product_references = match
        modules = patch.dict(sys.modules, {"src.pipeline": self.legacy, "src.video_analysis": self.analysis})
        modules.start()
        self.addCleanup(modules.stop)
        self.budget = patch("app.integrations.legacy.collector_worker.reserve", return_value={"reserved_at": "unit-time"})
        self.reserve = self.budget.start()
        self.addCleanup(self.budget.stop)

    def transport(self, request, timeout):
        self.sent.append(request)
        response = BytesIO(json.dumps({"id": "unit-response", "request_id": "unit-request",
            "choices": [{"message": {"content": json.dumps(self.reply)}}]}).encode())
        response.status = 200
        response.headers = {}
        return response

    def run_pipeline(self, rules=RULES, likes=20, views=100):
        module, image = self.legacy, self.image
        class LegacyPipeline:
            def __init__(self, *_args):
                self.config = {}
                self.download_calls = 0
            def _config_fingerprint(self):
                return "unit-config"
            def _set_metrics(self, row, metrics):
                row.update(likes=metrics.likes, views=metrics.views, metric_source="unit-metrics", metric_evidence="unit-evidence")
            def process_hit(self, *_args):
                row = {}
                try:
                    self._set_metrics(row, SimpleNamespace(likes=likes, views=views))
                    row.update(module.match_product_references("unit-product", [image], [image], self.config))
                    if row["reference_product_match"] == "pass":
                        self.download_calls += 1
                        row.update(decision="accepted", reason="unit-only-download-boundary")
                    elif row["reference_product_match"] == "uncertain":
                        row.update(decision="manual_review", reason="product_reference_uncertain")
                    else:
                        row.update(decision="rejected", reason="product_reference_mismatch")
                except Exception as exc:
                    row.update(decision="manual_review", reason="processing_error", error=str(exc))
                return row
        pipeline = single_task_pipeline(LegacyPipeline, self.root, factory_rule_snapshot(rules))
        with factory_paid_requests(self.root, "unit-task", {}, evidence_dir=self.root / "evidence", factory_pipeline=pipeline):
            row = pipeline.process_hit(None, None, None, {})
        return pipeline, row

    def test_one_existing_product_request_produces_verified_presence_before_download(self):
        pipeline, row = self.run_pipeline()
        self.assertEqual(len(self.sent), 1)
        self.reserve.assert_called_once()
        sent = json.loads(self.sent[0].data)
        self.assertIn(PRESENCE_GUIDANCE, sent["messages"][0]["content"])
        self.assertEqual(pipeline.download_calls, 1)
        self.assertEqual(row["decision"], "accepted")
        self.assertIs(row["watermark_detected"], False)
        evidence = row["presence_evidence"]
        self.assertEqual(evidence["protocol"], PRESENCE_PROTOCOL)
        self.assertFalse(evidence["full_video_coverage"])
        self.assertEqual(evidence["scope"], "sampled_video_frames")
        self.assertEqual(evidence["provider_response_id"], "unit-response")
        self.assertEqual(evidence["inputs"][0]["sha256"], hashlib.sha256(self.image.read_bytes()).hexdigest())
        receipt = json.loads(next((self.root / "evidence").glob("product-response-*.json")).read_text())
        self.assertEqual(receipt["protocol"], PRESENCE_PROTOCOL)
        self.assertEqual(receipt["factory_rules_sha256"], factory_rule_snapshot(RULES)["sha256"])
        self.assertEqual(receipt["request_sha256"], hashlib.sha256(self.sent[0].data).hexdigest())
        self.assertEqual(receipt["request_protocol"]["legacy_schema_replacements"], 1)
        self.assertEqual(receipt["request_protocol"]["required_fields"], ["product_match", "confidence", "reason", "overlay", "watermark", "subtitle"])
        self.assertEqual(receipt["request_protocol"]["schema_sha256"], hashlib.sha256(PRESENCE_RESPONSE_GUIDANCE.encode()).hexdigest())
        self.assertNotIn("base64", json.dumps(receipt))

    def test_actual_legacy_user_schema_is_replaced_without_changing_identity_or_images(self):
        self.run_pipeline()
        sent = json.loads(self.sent[0].data)
        user = sent["messages"][1]["content"]
        self.assertEqual(user[0]["text"], self.identity_intro + PRESENCE_RESPONSE_GUIDANCE + self.identity_pass_rule)
        self.assertEqual(user[1:], self.user_content[1:])
        self.assertNotIn(LEGACY_PRODUCT_RESPONSE_GUIDANCE, json.dumps(sent))
        for subject in ("overlay", "watermark", "subtitle"):
            self.assertIn('"' + subject + '": {"detected": true|false|null, "confidence": 0.0-1.0, "reason": "video-frame evidence"}', user[0]["text"])
        self.assertIn("including a confident fail or confident absence", user[0]["text"])
        self.assertIn("product confidence is not a similarity score", user[0]["text"])
        self.assertEqual(sent["response_format"], {"type": "json_object"})
        self.assertEqual(len(self.sent), 1)

    def test_string_user_schema_is_aligned_too(self):
        self.user_content = self.identity_intro + LEGACY_PRODUCT_RESPONSE_GUIDANCE + self.identity_pass_rule
        self.run_pipeline()
        user = json.loads(self.sent[0].data)["messages"][1]["content"]
        self.assertEqual(user, self.identity_intro + PRESENCE_RESPONSE_GUIDANCE + self.identity_pass_rule)
        self.assertNotIn(LEGACY_PRODUCT_RESPONSE_GUIDANCE, user)

    def test_user_without_old_schema_still_requests_all_presence_fields(self):
        self.user_content[0]["text"] = self.identity_intro + self.identity_pass_rule
        original = json.loads(json.dumps(self.user_content))
        self.run_pipeline()
        user = json.loads(self.sent[0].data)["messages"][1]["content"]
        self.assertEqual(user[0], {"type": "text", "text": PRESENCE_RESPONSE_GUIDANCE})
        self.assertEqual(user[1:], original)

    def test_known_mismatch_is_rejected_and_cannot_reach_any_download_strategy(self):
        self.reply["subtitle"]["detected"] = True
        pipeline, row = self.run_pipeline()
        self.assertEqual((row["decision"], row["reason"]), ("rejected", "factory_subtitle_requirement"))
        self.assertEqual(pipeline.download_calls, 0)
        self.assertEqual(len(self.sent), 1)

    def test_unknown_string_boolean_low_confidence_and_missing_evidence_never_download(self):
        for item in ({"detected": "false", "confidence": .99, "reason": "not a boolean"},
                     {"detected": None, "confidence": .99, "reason": "ambiguous"},
                     {"detected": False, "confidence": .84, "reason": "low confidence"},
                     {"detected": False, "confidence": .99, "reason": ""}, {}):
            with self.subTest(item=item):
                self.reply["watermark"] = item
                pipeline, row = self.run_pipeline()
                self.assertEqual((row["decision"], row["reason"]), ("manual_review", "factory_detection_unverified"))
                self.assertIsNone(row["watermark_detected"])
                self.assertEqual(pipeline.download_calls, 0)

    def test_any_rules_do_not_change_existing_request_or_require_detection(self):
        rules = {**RULES, **{key + "_requirement": "any" for key in ("overlay", "watermark", "subtitle")}}
        self.reply = {"product_match": "pass", "confidence": .99, "reason": "unit match"}
        pipeline, row = self.run_pipeline(rules)
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn(PRESENCE_PROTOCOL, self.sent[0].data.decode())
        self.assertEqual(json.loads(self.sent[0].data)["messages"][1]["content"], self.user_content)
        self.assertNotIn("presence_evidence", row)
        self.assertEqual(pipeline.download_calls, 1)

    def test_metric_fail_uses_no_ai_or_download(self):
        pipeline, row = self.run_pipeline(likes=0)
        self.assertEqual((row["decision"], row["reason"]), ("rejected", "factory_metric_threshold"))
        self.assertEqual(len(self.sent), 0)
        self.reserve.assert_not_called()
        self.assertEqual(pipeline.download_calls, 0)

    def test_product_mismatch_remains_rejected_even_if_presence_unknown(self):
        self.reply = {"product_match": "fail", "confidence": .99, "reason": "unit different product"}
        pipeline, row = self.run_pipeline()
        self.assertEqual((row["decision"], row["reason"]), ("rejected", "product_reference_mismatch"))
        self.assertEqual(pipeline.download_calls, 0)

    def test_known_presence_failure_rejects_uncertain_product_without_download(self):
        self.reply.update(product_match="uncertain", confidence=.4, reason="unit product identity uncertain")
        self.reply["overlay"].update(detected=True, confidence=.95)
        self.reply["subtitle"].update(detected=True, confidence=.98)
        pipeline, row = self.run_pipeline()
        self.assertEqual((row["decision"], row["reason"]), ("rejected", "factory_overlay_requirement"))
        self.assertEqual(row["reference_product_match"], "uncertain")
        self.assertIs(row["overlay_detected"], True)
        self.assertIs(row["subtitle_detected"], True)
        self.assertEqual(pipeline.download_calls, 0)
        self.assertEqual(len(self.sent), 1)

    def test_unknown_presence_does_not_override_uncertain_product_reason(self):
        self.reply = {"product_match": "uncertain", "confidence": .4, "reason": "unit product identity uncertain"}
        pipeline, row = self.run_pipeline()
        self.assertEqual((row["decision"], row["reason"]), ("manual_review", "product_reference_uncertain"))
        self.assertIsNone(row["overlay_detected"])
        self.assertEqual(pipeline.download_calls, 0)
        self.assertEqual(len(self.sent), 1)

    def test_known_presence_failure_does_not_replace_definite_product_rejection(self):
        self.reply.update(product_match="fail", confidence=.99, reason="unit different product")
        self.reply["overlay"].update(detected=True, confidence=.99)
        pipeline, row = self.run_pipeline()
        self.assertEqual((row["decision"], row["reason"]), ("rejected", "product_reference_mismatch"))
        self.assertIs(row["overlay_detected"], True)
        self.assertEqual(pipeline.download_calls, 0)

    def test_presence_reason_and_receipt_are_redacted(self):
        self.reply["overlay"]["reason"] = "unit-key unit-cookie"
        _, row = self.run_pipeline()
        saved = json.dumps(row["presence_evidence"])
        self.assertNotIn("unit-key", saved)
        self.assertNotIn("unit-cookie", saved)
        self.assertIn("[REDACTED]", saved)

    def test_unknown_reservation_never_reaches_transport(self):
        self.reserve.side_effect = ExternalBudgetExceeded("UNKNOWN_EXTERNAL_REQUEST: unit existing reservation")
        pipeline, _ = self.run_pipeline()
        self.assertEqual(self.sent, [])
        self.assertEqual(pipeline.download_calls, 0)

    def test_protocol_change_cannot_evade_an_old_task_product_reservation(self):
        directory = self.root / "external_budget"
        directory.mkdir()
        (directory / "old-authorization.json").write_text(json.dumps({"requests": [
            {"family": "vision", "request_key": "unit-task:reference:old-protocol"}]}))
        pipeline, row = self.run_pipeline()
        self.reserve.assert_not_called()
        self.assertEqual(self.sent, [])
        self.assertEqual(pipeline.download_calls, 0)

    def test_http_error_or_missing_status_cannot_supply_verified_presence(self):
        for status in (None, 403, 500):
            with self.subTest(status=status):
                result = presence_from_receipt({"content": json.dumps(self.reply), "status": "content_saved", "http_status": status},
                    .85, [], factory_rule_snapshot(RULES)["sha256"])
                self.assertIsNone(result["watermark_detected"])

    def test_old_presence_protocol_cannot_pass_current_cached_rules(self):
        snapshot = factory_rule_snapshot(RULES)
        row = {"decision": "accepted", "likes": 20, "views": 100,
            **{key + "_detected": False for key in ("overlay", "watermark", "subtitle")},
            "presence_evidence": {"protocol": "old-unsupported", "rules_sha256": snapshot["sha256"]}}
        result = regate_cached_row(row, snapshot)
        self.assertEqual((result["decision"], result["reason"]), ("manual_review", "factory_detection_unverified"))
        self.assertIsNone(result["overlay_detected"])

    def test_cached_known_product_rejection_is_not_downgraded_to_unknown_presence(self):
        row = {"decision": "rejected", "reason": "product_reference_mismatch", "likes": 20, "views": 100}
        checked = regate_cached_row(row, factory_rule_snapshot(RULES))
        self.assertEqual((checked["decision"], checked["reason"]), ("rejected", "product_reference_mismatch"))


class DetectionResumeTests(unittest.TestCase):
    def state(self):
        return {"identity": "unit-context", "status": "finished", "selected_hit": {"video_id": "123", "url": "https://www.tiktok.com/@unit/video/123"},
            "row": {"video_id": "123", "url": "https://www.tiktok.com/@unit/video/123", "likes": 20, "views": 100,
                "metric_source": "unit-source", "metric_evidence": "unit-metric-evidence", "reason": "factory_detection_unverified"},
            "recovery_evidence": {"completed_stages": ["metrics"]},
            "result": {"decision_reason": "factory_detection_unverified", "error_code": None}}

    def test_only_never_submitted_metrics_checkpoint_is_eligible(self):
        self.assertTrue(detection_resume_ready(self.state()))
        for key, value in (("preview_frames", "unit.png"), ("reference_product_match", "pass"), ("analysis_status", "completed"),
                           ("vidbee_task_id", "old-download"), ("download_path", "old.mp4"), ("presence_evidence", {"old": True})):
            state = self.state()
            state["row"][key] = value
            with self.subTest(key=key):
                self.assertFalse(detection_resume_ready(state))
        state = self.state()
        state["detection_resume"] = {"started_at": "unit-time"}
        self.assertFalse(detection_resume_ready(state))
        state = self.state()
        state["status"] = "external_inflight"
        self.assertFalse(detection_resume_ready(state))
        state = self.state()
        state["result"]["error_code"] = "UNKNOWN_EXTERNAL_REQUEST"
        self.assertFalse(detection_resume_ready(state))
        state = self.state()
        state["selected_hit"]["video_id"] = "other"
        self.assertFalse(detection_resume_ready(state))

    def test_reused_metrics_reads_no_browser_and_can_be_consumed_only_once(self):
        pipeline, metrics = ModuleType("src.pipeline"), ModuleType("src.metrics")
        original = lambda *_args: self.fail("must not re-read DOM metrics")
        pipeline.read_metrics = original
        metrics.MetricSnapshot = lambda likes, views, source, **values: SimpleNamespace(likes=likes, views=views, source=source, **values)
        with patch.dict(sys.modules, {"src.pipeline": pipeline, "src.metrics": metrics}):
            with reused_metrics(self.state()["row"]):
                snapshot = pipeline.read_metrics(None, "123")
                self.assertEqual((snapshot.likes, snapshot.views), (20, 100))
                with self.assertRaises(ValueError):
                    pipeline.read_metrics(None, "123")
            self.assertIs(pipeline.read_metrics, original)

    def test_unknown_checkpoint_cannot_be_turned_into_a_detection_retry(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            context = {"task_id": "unit-task"}
            state = self.state()
            state["identity"] = hashlib.sha256(json.dumps(context, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
            state["status"] = "external_inflight"
            (root / "state.json").write_text(json.dumps(state))
            result = execute(context, root, root, root / "result.json", root / "state.json", detection_resume=True)
            self.assertEqual(result["error_code"], "UNKNOWN_EXTERNAL_REQUEST")

    def test_full_worker_detection_resume_reuses_original_hit_metrics_and_then_caches(self):
        calls = []
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            (root / "config.yaml").write_text("unit-only: true\n")
            reference = root / "reference.png"
            reference.write_bytes(b"unit-reference")
            snapshot = factory_rule_snapshot(RULES)
            reference_hash = hashlib.sha256(reference.read_bytes()).hexdigest()
            fingerprint = hashlib.sha256(reference_hash.encode()).hexdigest()[:16]
            context = {"task_id": "unit-task", "country": "MX", "keyword": "unit-product", "context_id": "unit-context",
                "product_images": [str(reference)], "factory_rules": snapshot, "video_id": "123", "video_url": self.state()["selected_hit"]["url"]}
            state = self.state()
            state["identity"] = hashlib.sha256(json.dumps(context, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
            state["row"].update(country="MX", keyword="unit-product", context_id="unit-context", reference_image_fingerprint=fingerprint)
            state["recovery_evidence"].update(config_sha256=hashlib.sha256((root / "config.yaml").read_bytes()).hexdigest(),
                factory_rules_sha256=snapshot["sha256"], reference_image_fingerprint=fingerprint)
            state_path = root / "collector-state.json"
            state_path.write_text(json.dumps(state))
            pipeline_module = ModuleType("src.pipeline")
            class Pipeline:
                def __init__(self, *_args):
                    self.config = {}
                    self.logger = self.vidbee = None
                def _config_fingerprint(self):
                    return "unit-config"
                def _load_checkpoint(self, **_kwargs):
                    raise AssertionError("must not load an unrelated old batch")
                def _checkpoint_key(self, _keyword, video_id, context_id):
                    return context_id + ":" + video_id
                def _base_row(self, spec, hit):
                    return {"checkpoint_key": self._checkpoint_key(spec.keyword, hit.video_id, spec.context_id),
                        "video_id": hit.video_id, "url": hit.url, "country": spec.country, "keyword": spec.keyword, "context_id": spec.context_id}
                def _set_metrics(self, row, metrics):
                    row.update(likes=metrics.likes, views=metrics.views, metric_source=metrics.source, metric_evidence=metrics.evidence)
                def process_hit(self, browser, spec, hit, checkpoint):
                    calls.append(hit.video_id)
                    row = self._base_row(spec, hit)
                    self._set_metrics(row, pipeline_module.read_metrics(None, hit.video_id))
                    row.update(decision="rejected", reason="unit-known-product-mismatch")
                    return row
                def _write_outputs(self):
                    pass
            class Browser:
                failures_remaining = 1
                def __init__(self, *_args):
                    pass
                def connect(self):
                    if Browser.failures_remaining:
                        Browser.failures_remaining -= 1
                        raise OSError("isolated Chrome unavailable before any request")
                    return self
                def close(self):
                    pass
            def spec(keyword, references, fingerprint, _image_error, country, source_row, source_document, context_id):
                return SimpleNamespace(keyword=keyword, reference_images=references, reference_fingerprint=fingerprint,
                    country=country, source_row=source_row, source_document=source_document, context_id=context_id)
            pipeline_module.Pipeline = Pipeline
            pipeline_module.read_metrics = lambda *_args: self.fail("no repeated browser metric query")
            pipeline_module.match_product_references = lambda *_args: self.fail("isolated resume checkpoint test does not submit AI")
            pipeline_module.capture_product_preview_frames = lambda *_args: self.fail("isolated resume checkpoint test does not capture frames")
            analysis = ModuleType("src.video_analysis")
            analysis._semantic_open = lambda *_args: self.fail("no repeated semantic request")
            modules = {"src.pipeline": pipeline_module, "src.video_analysis": analysis}
            for name, values in {
                "src.browser": {"BrowserClient": Browser, "LoginRequired": type("LoginRequired", (Exception,), {}), "VerificationRequired": type("VerificationRequired", (Exception,), {})},
                "src.excel_input": {"KeywordSpec": spec},
                "src.tiktok_search": {"SearchHit": lambda url, identifier: SimpleNamespace(url=url, video_id=identifier), "search_keyword": lambda *_args: self.fail("no repeated search"), "video_id": lambda _url: "123"},
                "src.tencent_docs": {"TencentDocsLoginRequired": type("TencentDocsLoginRequired", (Exception,), {})},
                "src.metrics": {"MetricSnapshot": lambda likes, views, source, **values: SimpleNamespace(likes=likes, views=views, source=source, **values)},
            }.items():
                module = ModuleType(name)
                module.__dict__.update(values)
                modules[name] = module
            with patch.dict(sys.modules, modules), patch.object(sys, "path", sys.path.copy()):
                original_checkpoint = state_path.read_bytes()
                failed = execute(context, root, root, root / "failed/result.json", state_path, detection_resume=True)
                self.assertEqual(failed["error_code"], "COLLECTOR_ERROR")
                self.assertEqual(failed["legacy_result_reference"]["detection_resume_not_started"], {
                    "request_status": "NOT_SUBMITTED", "checkpoint_preserved": True, "paid_requests": 0, "search_count": 0,
                    "checkpoint_sha256": hashlib.sha256(original_checkpoint).hexdigest()})
                self.assertEqual(state_path.read_bytes(), original_checkpoint)
                self.assertEqual(calls, [])
                result = execute(context, root, root, root / "first/result.json", state_path, detection_resume=True)
                self.assertEqual(result["decision"], "rejected")
                self.assertEqual(result["video_id"], "123")
                self.assertEqual((result["likes"], result["views"]), (20, 100))
                self.assertEqual(result["metrics_provenance"]["mode"], "cached")
                self.assertEqual(calls, ["123"])
                saved = json.loads(state_path.read_text())
                self.assertEqual(saved["identity"], state["identity"])
                self.assertTrue(saved["detection_resume"]["metrics_reused"])
                (root / "second").mkdir()
                again = execute(context, root, root, root / "second/result.json", state_path, detection_resume=True)
                self.assertEqual(again["decision"], "rejected")
                self.assertEqual(calls, ["123"])


if __name__ == "__main__":
    unittest.main()
