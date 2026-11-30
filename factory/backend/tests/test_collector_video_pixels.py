import base64
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch
from urllib.request import Request

from app.integrations.legacy.collector_worker import (
    VIDEO_PIXEL_PROTOCOL, VIDEO_PIXEL_SCRIPT, FactoryRuleGate, VideoPixelPage, factory_paid_requests, factory_video_frames,
    jpeg_dimensions, verified_video_pixel_cache, video_pixel_proof,
)
from app.integrations.production_rules import factory_rule_snapshot


def jpeg():
    return base64.b64decode('/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/2wBDAQkJCQwLDBgNDRgyIRwhMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjL/wAARCAAwACADASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwDiqKKK+aPjwooooAKKKKACiiigAooooAKKKKAP/9k=')


class PixelPage:
    def __init__(self):
        self.image = jpeg()
        self.calls = []
        self.error = None
        self.url = "https://www.tiktok.com/@unit/video/123?lang=es"
        self.time = 0

    def evaluate(self, expression, argument):
        self.calls.append((expression, argument))
        if expression != VIDEO_PIXEL_SCRIPT:
            self.time = argument["fraction"] * 10
            return {"rect": {"x": 0, "y": 0, "width": 100, "height": 150}, "currentTime": self.time}
        if self.error:
            return {"error": self.error}
        return {"image": "data:image/jpeg;base64," + base64.b64encode(self.image).decode(),
                "video_url": self.url, "current_time": self.time, "width": 32, "height": 48, "ready_state": 2, "seeking": False}

    def capture_screenshot(self, *_args):
        raise AssertionError("native webpage screenshot must never be used")


def legacy_capture(page, output_dir, video_id, sample_count, wait_ms, min_file_bytes):
    directory = Path(output_dir) / str(video_id)
    existing = sorted(directory.glob("preview-*.jpg"))
    if len(existing) >= sample_count:
        return existing[:sample_count]
    paths = []
    for index in range(sample_count):
        frame = page.evaluate("unit-unchanged-legacy-seek", {"fraction": (index + 1) / (sample_count + 1), "waitMs": wait_ms})
        try:
            image = page.capture_screenshot(frame["rect"])
        except RuntimeError:
            continue
        if len(image) < min_file_bytes:
            continue
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"preview-{index + 1:02d}.jpg"
        path.write_bytes(image)
        paths.append(path)
    if not paths:
        raise RuntimeError("unit no safe pixels")
    return paths


class VideoPixelTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.page = PixelPage()
        self.module = ModuleType("src.pipeline")
        self.module.capture_product_preview_frames = legacy_capture
        modules = patch.dict(sys.modules, {"src.pipeline": self.module})
        modules.start()
        self.addCleanup(modules.stop)
        self.output, self.evidence = self.root / "data", self.root / "evidence"

    def capture(self, samples=3):
        with factory_video_frames(self.evidence, "unit-task"):
            return self.module.capture_product_preview_frames(self.page, self.output, "123", samples, 100, 1)

    def test_versioned_preview_directory_is_bound_and_old_policy_is_not_reused(self):
        def versioned_capture(page, output_dir, video_id, sample_count, wait_ms, min_file_bytes):
            paths = legacy_capture(page, output_dir, video_id, sample_count, wait_ms, min_file_bytes)
            result = []
            for path in paths:
                directory = path.parent / self.module.PREVIEW_SAMPLING_VERSION
                directory.mkdir(exist_ok=True)
                target = directory / path.name
                path.rename(target)
                result.append(target)
            return result
        self.module.capture_product_preview_frames = versioned_capture
        self.module.PREVIEW_SAMPLING_VERSION = "edge-inclusive-v2"
        first = self.capture()
        self.assertTrue(all(path.parent.name == "edge-inclusive-v2" for path in first))
        calls = len(self.page.calls)
        self.assertEqual(self.capture(), first)
        self.assertEqual(len(self.page.calls), calls)
        self.module.PREVIEW_SAMPLING_VERSION = "edge-head-inclusive-v3"
        second = self.capture()
        self.assertTrue(all(path.parent.name == "edge-head-inclusive-v3" for path in second))
        self.assertGreater(len(self.page.calls), calls)
        self.assertTrue(all(path.exists() for path in first))

    def paid_modules(self):
        analysis = ModuleType("src.video_analysis")
        analysis._api_configuration = lambda _config: ("https://unit.invalid/chat/completions", "unit-model", "unit-key", 5)
        analysis._semantic_open = lambda *_args, **_kwargs: self.fail("no semantic request in raw-frame test")
        self.sent = []
        def transport(request, timeout):
            self.sent.append(request)
            content = {"product_match": "pass", "confidence": .99, "reason": "unit product",
                **{key: {"detected": False, "confidence": .99, "reason": "unit raw-frame evidence"} for key in ("overlay", "watermark", "subtitle")}}
            response = BytesIO(json.dumps({"id": "unit-response", "request_id": "unit-request",
                "choices": [{"message": {"content": json.dumps(content)}}]}).encode())
            response.status, response.headers = 200, {}
            return response
        analysis.urllib = SimpleNamespace(request=SimpleNamespace(urlopen=transport))
        def match(_keyword, _references, _previews, _config):
            request = Request("https://unit.invalid/chat/completions", data=json.dumps({"messages": [
                {"role": "user", "content": "unit schema"}]}).encode())
            with analysis.urllib.request.urlopen(request, timeout=5) as incoming:
                content = json.loads(json.loads(incoming.read())["choices"][0]["message"]["content"])
            return {"product_match": content["product_match"], "reference_product_match": content["product_match"],
                "reference_product_confidence": content["confidence"], "reference_product_match_reason": content["reason"]}
        self.module.match_product_references = match
        return patch.dict(sys.modules, {"src.video_analysis": analysis})

    def test_canvas_pixels_with_original_seek_are_used_not_webpage_screenshot(self):
        paths = self.capture()
        self.assertEqual(len(paths), 3)
        self.assertEqual([expression for expression, _ in self.page.calls], ["unit-unchanged-legacy-seek", VIDEO_PIXEL_SCRIPT] * 3)
        self.assertTrue(all(path.read_bytes() == self.page.image for path in paths))
        proof = video_pixel_proof(self.evidence, "unit-task", paths)
        self.assertEqual(proof["protocol"], VIDEO_PIXEL_PROTOCOL)
        self.assertEqual(proof["scope"], "video_pixels")
        self.assertFalse(proof["includes_page_ui"])
        self.assertEqual([frame["current_time"] for frame in proof["frames"]], [2.5, 5, 7.5])
        self.assertEqual(proof["manifest_sha256"], hashlib.sha256(Path(proof["manifest_path"]).read_bytes()).hexdigest())
        self.assertIs(self.module.capture_product_preview_frames, legacy_capture)

    def test_legacy_screenshot_cache_is_preserved_but_not_reused(self):
        old = self.output / "123" / "preview-01.jpg"
        old.parent.mkdir(parents=True)
        old.write_bytes(b"old webpage UI screenshot")
        paths = self.capture(1)
        self.assertNotEqual(paths[0], old)
        self.assertIn(VIDEO_PIXEL_PROTOCOL, str(paths[0]))
        self.assertEqual(old.read_bytes(), b"old webpage UI screenshot")
        self.assertEqual(len(self.page.calls), 2)

    def test_verified_clean_cache_reuses_only_exact_task_and_config(self):
        first = self.capture()
        self.page.calls.clear()
        self.assertEqual(self.capture(), first)
        self.assertEqual(self.page.calls, [])
        manifest = json.loads((self.evidence / "product-video-capture.json").read_text())
        self.assertTrue(manifest["reused"])
        self.assertIsNone(video_pixel_proof(self.evidence, "another-task", first))
        self.assertIsNone(video_pixel_proof(self.evidence, "unit-task", list(reversed(first))))
        changed = self.capture(2)
        self.assertNotEqual(changed[0], first[0])
        self.assertEqual(len(self.page.calls), 4)

    def test_tampered_clean_frame_is_not_reused_or_proven_and_old_file_is_retained(self):
        first = self.capture()
        first[0].write_bytes(b"tampered")
        self.assertIsNone(video_pixel_proof(self.evidence, "unit-task", first))
        second = self.capture()
        self.assertNotEqual(second[0], first[0])
        self.assertEqual(first[0].read_bytes(), b"tampered")
        self.assertIsNotNone(video_pixel_proof(self.evidence, "unit-task", second))

    def test_unproven_manifest_protocol_is_not_trusted(self):
        paths = self.capture()
        manifest_path = self.output / VIDEO_PIXEL_PROTOCOL / "123" / "manifest.json"
        value = json.loads(manifest_path.read_text())
        value["protocol"] = "webpage-screenshot"
        manifest_path.write_text(json.dumps(value))
        self.assertIsNone(verified_video_pixel_cache(manifest_path, value["identity"]))
        self.assertIsNone(video_pixel_proof(self.evidence, "unit-task", paths))
        self.assertNotEqual(self.capture()[0], paths[0])

    def test_cors_is_closed_and_does_not_fallback_to_screenshot(self):
        self.page.error = "video_canvas_cors_denied"
        with self.assertRaisesRegex(RuntimeError, "video_canvas_cors_denied"):
            VideoPixelPage(self.page, "123").capture_screenshot({"x": 0})
        with self.assertRaisesRegex(RuntimeError, "unit no safe pixels"):
            self.capture()
        self.assertFalse((self.evidence / "product-video-capture.json").exists())
        self.assertIs(self.module.capture_product_preview_frames, legacy_capture)

    def test_video_identity_and_jpeg_dimensions_must_match(self):
        self.page.url = "https://www.tiktok.com/@unit/video/1234"
        with self.assertRaisesRegex(RuntimeError, "source_identity_mismatch"):
            VideoPixelPage(self.page, "123").capture_screenshot({})
        self.page.url = "https://www.tiktok.com/@unit/video/123"
        self.page.image = b"invalid jpeg"
        with self.assertRaises(ValueError):
            VideoPixelPage(self.page, "123").capture_screenshot({})

    def test_partial_capture_does_not_publish_complete_manifest(self):
        calls = 0
        evaluate = self.page.evaluate
        def partial(expression, argument):
            nonlocal calls
            if expression == VIDEO_PIXEL_SCRIPT:
                calls += 1
                if calls == 2:
                    return {"error": "video_pixels_not_ready"}
            return evaluate(expression, argument)
        self.page.evaluate = partial
        with self.assertRaisesRegex(RuntimeError, "incomplete_clean_video_capture:2/3"):
            self.capture()
        self.assertFalse((self.evidence / "product-video-capture.json").exists())

    def test_cache_cannot_escape_capture_directory(self):
        self.capture()
        manifest_path = self.output / VIDEO_PIXEL_PROTOCOL / "123" / "manifest.json"
        value = json.loads(manifest_path.read_text())
        value["frames"][0]["path"] = "../../outside.jpg"
        manifest_path.write_text(json.dumps(value))
        self.assertIsNone(verified_video_pixel_cache(manifest_path, value["identity"]))

    def test_partial_failure_manifest_records_each_sample_and_keeps_good_files(self):
        evaluate = self.page.evaluate
        def partial(expression, argument):
            result = evaluate(expression, argument)
            if expression == VIDEO_PIXEL_SCRIPT and self.page.time == 5:
                return {"error": "video_decode_timeout", "current_time": 5, "ready_state": 1, "seeking": True}
            return result
        self.page.evaluate = partial
        with patch("app.integrations.legacy.collector_worker.reserve") as reserve:
            with self.assertRaisesRegex(RuntimeError, "incomplete_clean_video_capture:2/3"):
                self.capture()
            reserve.assert_not_called()
        manifest_path, = (self.output / VIDEO_PIXEL_PROTOCOL / "123").glob("capture-*/failure-manifest.json")
        manifest = json.loads(manifest_path.read_text())
        self.assertEqual((manifest["status"], manifest["paid_requests"], manifest["includes_page_ui"]), ("incomplete", 0, False))
        self.assertEqual([sample["ordinal"] for sample in manifest["samples"]], [1, 2, 3, 2])
        self.assertEqual([sample["expected_time"] for sample in manifest["samples"]], [2.5, 5, 7.5, 5])
        self.assertEqual((manifest["samples"][-1]["attempt"], manifest["samples"][-1]["retry_of"]), (2, 2))
        self.assertEqual(manifest["samples"][1]["error"], "video_decode_timeout")
        self.assertEqual((manifest["samples"][1]["ready_state"], manifest["samples"][1]["seeking"]), (1, True))
        self.assertEqual(len(manifest["files"]), 2)
        for file in manifest["files"]:
            path = manifest_path.parent.parent / file["path"]
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), file["sha256"])
            self.assertEqual(path.stat().st_size, file["size"])
        self.assertFalse((self.evidence / "product-video-capture.json").exists())
        self.assertIsNone(verified_video_pixel_cache(manifest_path, manifest["identity"]))

    def test_only_missing_eighth_sample_retries_once_and_keeps_original_eight_files(self):
        evaluate, eighth_captures, before = self.page.evaluate, [0], {}
        def transient(expression, argument):
            if expression != VIDEO_PIXEL_SCRIPT and argument["fraction"] == .8 and eighth_captures[0] == 1:
                for path in self.output.glob("**/preview-*.jpg"):
                    before[path] = (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
            result = evaluate(expression, argument)
            if expression == VIDEO_PIXEL_SCRIPT and self.page.time == 8:
                eighth_captures[0] += 1
                if eighth_captures[0] == 1:
                    return {"error": "video_decode_timeout", "current_time": 8, "ready_state": 1, "seeking": True}
            return result
        self.page.evaluate = transient
        with patch("app.integrations.legacy.collector_worker.reserve") as reserve:
            paths = self.capture(9)
            reserve.assert_not_called()
        self.assertEqual(len(before), 8)
        self.assertEqual([path.name for path in paths], [f"preview-{i:02d}.jpg" for i in range(1, 10)])
        for path, fingerprint in before.items():
            self.assertEqual((hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns), fingerprint)
        seeks = [argument["fraction"] for expression, argument in self.page.calls if expression != VIDEO_PIXEL_SCRIPT]
        self.assertEqual(seeks, [i/10 for i in range(1, 10)]+[.8])
        manifest = json.loads((self.evidence / "product-video-capture.json").read_text())
        self.assertEqual([frame["ordinal"] for frame in manifest["frames"]], list(range(1, 10)))
        self.assertEqual([frame["current_time"] for frame in manifest["frames"]], list(range(1, 10)))
        self.assertEqual((manifest["samples"][7]["error"], manifest["samples"][-1]["status"]), ("video_decode_timeout", "captured"))
        self.assertEqual((manifest["samples"][-1]["retry_of"], manifest["samples"][-1]["attempt"]), (8, 2))
        self.assertIsNotNone(video_pixel_proof(self.evidence, "unit-task", paths))
        self.page.calls.clear()
        self.assertEqual(self.capture(9), paths)
        self.assertEqual(self.page.calls, [])

    def test_missing_sample_timeout_again_preserves_eight_files_and_failure_manifest(self):
        evaluate = self.page.evaluate
        def timeout(expression, argument):
            result = evaluate(expression, argument)
            if expression == VIDEO_PIXEL_SCRIPT and self.page.time == 8:
                return {"error": "video_decode_timeout", "current_time": 8, "ready_state": 1, "seeking": True}
            return result
        self.page.evaluate = timeout
        with patch("app.integrations.legacy.collector_worker.reserve") as reserve:
            with self.assertRaisesRegex(RuntimeError, "incomplete_clean_video_capture:8/9"):
                self.capture(9)
            reserve.assert_not_called()
        manifest_path, = self.output.glob("**/failure-manifest.json")
        manifest = json.loads(manifest_path.read_text())
        self.assertEqual(len(manifest["files"]), 8)
        self.assertEqual(len(manifest["samples"]), 10)
        self.assertEqual(manifest["samples"][-1]["error"], "video_decode_timeout")
        self.assertEqual(manifest["paid_requests"], 0)
        self.assertEqual(sum(expression != VIDEO_PIXEL_SCRIPT and argument["fraction"] == .8 for expression, argument in self.page.calls), 2)
        self.assertFalse((manifest_path.parent / "123/preview-08.jpg").exists())
        self.assertFalse((self.evidence / "product-video-capture.json").exists())

    def test_non_decode_identity_or_cors_failure_is_not_retried(self):
        evaluate = self.page.evaluate
        def cors(expression, argument):
            result = evaluate(expression, argument)
            return {"error": "video_canvas_cors_denied"} if expression == VIDEO_PIXEL_SCRIPT and self.page.time == 8 else result
        self.page.evaluate = cors
        with self.assertRaisesRegex(RuntimeError, "incomplete_clean_video_capture:8/9"):
            self.capture(9)
        self.assertEqual(sum(expression != VIDEO_PIXEL_SCRIPT and argument["fraction"] == .8 for expression, argument in self.page.calls), 1)
        manifest_path, = self.output.glob("**/failure-manifest.json")
        self.assertEqual(len(json.loads(manifest_path.read_text())["samples"]), 9)

    def test_retried_sample_still_must_meet_existing_minimum_file_bytes(self):
        normal, count = jpeg(), [0]
        comment = b"unit JPEG comment"*100
        self.page.image = normal[:2]+b"\xff\xfe"+(len(comment)+2).to_bytes(2, "big")+comment+normal[2:]
        evaluate = self.page.evaluate
        def too_small(expression, argument):
            if expression == VIDEO_PIXEL_SCRIPT and self.page.time == 8:
                count[0] += 1
                if count[0] == 1:
                    return {"error": "video_decode_timeout", "current_time": 8, "ready_state": 1, "seeking": True}
                self.page.image = normal
            return evaluate(expression, argument)
        self.page.evaluate = too_small
        with factory_video_frames(self.evidence, "unit-task"), patch("app.integrations.legacy.collector_worker.reserve") as reserve:
            with self.assertRaisesRegex(RuntimeError, "incomplete_clean_video_capture:8/9"):
                self.module.capture_product_preview_frames(self.page, self.output, "123", 9, 100, 1000)
            reserve.assert_not_called()
        manifest_path, = self.output.glob("**/failure-manifest.json")
        manifest = json.loads(manifest_path.read_text())
        self.assertEqual((manifest["samples"][-1]["status"], manifest["samples"][-1]["error"]), ("failed", "empty_video_screenshot"))
        self.assertEqual(len(manifest["files"]), 8)
        self.assertFalse((manifest_path.parent / "123/preview-08.jpg").exists())

    def test_all_failed_capture_still_saves_manifest_and_original_error(self):
        self.page.error = "video_canvas_cors_denied"
        with self.assertRaisesRegex(RuntimeError, "unit no safe pixels"):
            self.capture()
        manifest_path, = (self.output / VIDEO_PIXEL_PROTOCOL / "123").glob("capture-*/failure-manifest.json")
        manifest = json.loads(manifest_path.read_text())
        self.assertEqual(len(manifest["samples"]), 3)
        self.assertEqual(manifest["files"], [])
        self.assertTrue(all(row["error"] == "video_canvas_cors_denied" for row in manifest["samples"]))
        self.assertFalse((self.evidence / "product-video-capture.json").exists())

    def test_undecoded_or_wrong_time_response_is_not_accepted_as_frame(self):
        evaluate = self.page.evaluate
        for change, error in (({"seeking": True}, "video_pixels_not_decoded"),
                              ({"ready_state": 1}, "video_pixels_not_decoded"),
                              ({"current_time": 7.5}, "video_pixel_target_time_mismatch")):
            with self.subTest(change=change):
                def changed(expression, argument):
                    result = evaluate(expression, argument)
                    return {**result, **change} if expression == VIDEO_PIXEL_SCRIPT else result
                self.page.evaluate = changed
                proxy = VideoPixelPage(self.page, "123")
                frame = proxy.evaluate("unit-unchanged-legacy-seek", {"fraction": .25, "waitMs": 100})
                with self.assertRaisesRegex(RuntimeError, error):
                    proxy.capture_screenshot(frame["rect"])
                self.assertEqual(proxy.frames, [])
                self.assertEqual(proxy.samples[0]["status"], "failed")
                self.assertEqual(proxy.samples[0]["error"], error)

    def test_proof_cannot_point_to_another_tasks_valid_cache(self):
        paths = self.capture()
        self.assertIsNotNone(video_pixel_proof(self.evidence, "unit-task", paths))
        with tempfile.TemporaryDirectory() as another_task:
            external_root = Path(another_task)
            external_dir = external_root / "evidence"
            external_dir.mkdir()
            external_manifest = external_dir / "product-video-capture.json"
            external_manifest.write_bytes((self.evidence / "product-video-capture.json").read_bytes())
            self.assertIsNone(video_pixel_proof(external_dir, "unit-task", paths))

    def test_captured_source_domain_and_current_time_must_be_valid(self):
        self.page.url = "https://evil.invalid/@unit/video/123"
        with self.assertRaisesRegex(RuntimeError, "source_identity_mismatch"):
            VideoPixelPage(self.page, "123").capture_screenshot({})
        self.page.url = "https://www.tiktok.com/@unit/video/123"
        self.page.time = float("nan")
        with self.assertRaisesRegex(RuntimeError, "invalid_video_pixel_time"):
            VideoPixelPage(self.page, "123").capture_screenshot({})
        for malformed in (b"", b"\xff\xd8\xff\xff\xff\xd9", b"\xff\xd8\xff\xc0\x00\x00\xff\xd9"):
            with self.assertRaises(ValueError):
                jpeg_dimensions(malformed)

    def test_required_raw_proof_fails_before_fee_reservation_or_transport(self):
        frame = self.root / "unproven.jpg"
        frame.write_bytes(self.page.image)
        outcome = {}
        with self.paid_modules(), patch("app.integrations.legacy.collector_worker.reserve") as debit:
            with factory_paid_requests(self.root, "unit-task", outcome, evidence_dir=self.evidence, require_video_pixels=True):
                with self.assertRaises(FactoryRuleGate):
                    self.module.match_product_references("unit-product", [frame], [frame], {})
            debit.assert_not_called()
        self.assertEqual(self.sent, [])
        self.assertEqual(outcome["error_code"], "VIDEO_PIXEL_EVIDENCE_MISSING")
        self.assertFalse(self.evidence.exists())

    def test_required_valid_raw_proof_is_attached_to_exact_request_result(self):
        paths = self.capture()
        rules = factory_rule_snapshot({"min_views": 100, "min_likes": 1, "product_match_min_confidence": .85,
            "overlay_requirement": "absent", "watermark_requirement": "absent", "subtitle_requirement": "absent"})
        with self.paid_modules(), patch("app.integrations.legacy.collector_worker.reserve", return_value={"reserved_at": "unit-time"}) as debit:
            with factory_paid_requests(self.root, "unit-task", {}, evidence_dir=self.evidence, require_video_pixels=True):
                result = self.module.match_product_references("unit-product", paths[:1], paths, {"_factory_rules_snapshot": rules})
            debit.assert_called_once()
        self.assertEqual(len(self.sent), 1)
        proof = result["presence_evidence"]["frame_capture"]
        self.assertEqual(proof["protocol"], VIDEO_PIXEL_PROTOCOL)
        self.assertEqual([frame["sha256"] for frame in proof["frames"]], [item["sha256"] for item in result["presence_evidence"]["inputs"]])
        self.assertEqual(result["presence_evidence"]["provider_response_id"], "unit-response")


@unittest.skipUnless(shutil.which("node"), "Node.js is required for the actual async pixel-script test")
class DecodedPixelScriptTests(unittest.TestCase):
    def run_script(self, scenario):
        harness = """const scenario = JSON.parse(process.argv[1]);
let now=0, ticks=0, draws=0, plays=0, seeks=0, actualTime=0;
const rect={x:0,y:0,width:100,height:150};
const video={readyState:1,seeking:true,videoWidth:32,videoHeight:48,paused:!!scenario.paused,
    get currentTime(){return actualTime;},
    set currentTime(value){seeks++; if(!scenario.stuckTime) actualTime=value;},
    getBoundingClientRect(){return rect;},pause(){this.paused=true;},
    play(){this.paused=false; plays++; return Promise.resolve();}};
global.performance={now:()=>now};
global.location={href:'https://www.tiktok.com/@unit/video/123'};
global.getComputedStyle=()=>({display:'block',visibility:'visible'});
global.setTimeout=(resolve,ms)=>{
    now+=ms; ticks++;
    if(!scenario.neverDecode && ticks>=(scenario.stuckTime ? 2 : 3)){video.readyState=2; video.seeking=false;}
    resolve();
};
global.document={querySelectorAll:()=>[video],createElement:()=>({
    getContext:()=>({drawImage:()=>{
        if(video.seeking || video.readyState<2 || Math.abs(video.currentTime-2.5)>.1) throw Error('draw before decoded target');
        draws++; if(scenario.cors) throw {name:'SecurityError'};
    }}), toDataURL:()=> 'data:image/jpeg;base64,unit-jpeg'})};
const capture=SCRIPT;
capture({rect,expectedTime:2.5,waitMs:scenario.neverDecode || scenario.stuckTime ? 250 : 500}).then(result=>{
    console.log(JSON.stringify({result,draws,plays,seeks,ticks,elapsed:now,paused:video.paused}));
}).catch(error=>{console.error(error);process.exitCode=1});
""".replace("SCRIPT", VIDEO_PIXEL_SCRIPT)
        result = subprocess.run([shutil.which("node"), "-e", harness, json.dumps(scenario)],
            check=True, capture_output=True, text=True, timeout=5)
        return json.loads(result.stdout)

    def test_actual_async_script_waits_for_decoded_seek_and_preserves_playback(self):
        actual = self.run_script({})
        self.assertEqual((actual["ticks"], actual["draws"], actual["plays"]), (3, 1, 1))
        self.assertEqual(actual["result"]["ready_state"], 2)
        self.assertFalse(actual["result"]["seeking"])
        self.assertEqual(actual["result"]["current_time"], 2.5)
        self.assertFalse(actual["paused"])

    def test_actual_script_times_out_without_drawing_missing_pixels(self):
        actual = self.run_script({"neverDecode": True})
        self.assertEqual(actual["result"]["error"], "video_decode_timeout")
        self.assertEqual((actual["elapsed"], actual["draws"]), (250, 0))
        self.assertEqual(actual["result"]["ready_state"], 1)
        self.assertTrue(actual["result"]["seeking"])

    def test_actual_script_wrong_time_remains_failure_even_if_decoded(self):
        actual = self.run_script({"stuckTime": True})
        self.assertEqual(actual["result"]["error"], "video_decode_timeout")
        self.assertEqual(actual["result"]["current_time"], 0)
        self.assertEqual(actual["result"]["expected_time"], 2.5)
        self.assertEqual(actual["draws"], 0)

    def test_actual_script_cors_failure_never_returns_an_image(self):
        actual = self.run_script({"cors": True})
        self.assertEqual(actual["result"]["error"], "video_canvas_cors_denied")
        self.assertNotIn("image", actual["result"])

    def test_actual_script_does_not_autoplay_originally_paused_video(self):
        actual = self.run_script({"paused": True})
        self.assertEqual((actual["draws"], actual["plays"]), (1, 0))
        self.assertTrue(actual["paused"])


if __name__ == "__main__":
    unittest.main()
