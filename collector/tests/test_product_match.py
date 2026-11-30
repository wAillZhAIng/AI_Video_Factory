from __future__ import annotations

import json
import os
import tempfile
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from src.config import load_config
from src.video_analysis import ProductPreviewUnavailable, _VIDEO_FRAME_SCRIPT, capture_product_preview_frames, match_product_references


class _Response:
    def __init__(self, payload: dict):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        return None

    def read(self) -> bytes:
        return json.dumps(self.payload).encode("utf-8")


class _PreviewPage:
    def __init__(self):
        self.fractions: list[float] = []
        self.clips: list[dict[str, float]] = []

    def evaluate(self, _script: str, argument: dict[str, float]) -> dict:
        self.fractions.append(argument["fraction"])
        return {"duration": 35.0, "rect": {"x": 10, "y": 20, "width": 180, "height": 320}}

    def capture_screenshot(self, clip: dict[str, float]) -> bytes:
        self.clips.append(clip)
        return b"x" * 2048


class ProductMatchTest(unittest.TestCase):
    def _images(self, root: Path) -> tuple[Path, Path]:
        reference = root / "reference.png"
        preview = root / "preview.jpg"
        reference.write_bytes(b"reference")
        preview.write_bytes(b"preview")
        return reference, preview

    def test_disabled_api_does_not_make_a_network_request(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reference, preview = self._images(Path(tmp))
            with patch("src.video_analysis.urllib.request.urlopen") as urlopen:
                result = match_product_references("product", [reference], [preview], {"product_match_api_enabled": False})

            self.assertEqual(result["product_match"], "uncertain")
            self.assertEqual(result["reference_product_match_reason"], "product_match_api_disabled")
            urlopen.assert_not_called()

    def test_missing_key_environment_variable_is_reported_without_a_request(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reference, preview = self._images(Path(tmp))
            config = {
                "product_match_api_enabled": True,
                "product_match_api_base_url": "https://vision.example/v1",
                "product_match_api_model": "vision-model",
                "product_match_api_key_env": "MISSING_VISION_KEY",
            }
            with patch.dict(os.environ, {}, clear=True), patch("src.video_analysis.urllib.request.urlopen") as urlopen:
                result = match_product_references("product", [reference], [preview], config)

            self.assertEqual(result["product_match"], "uncertain")
            self.assertEqual(result["reference_product_match_reason"], "product_match_api_key_env_missing:MISSING_VISION_KEY")
            urlopen.assert_not_called()

    def test_api_pass_sends_only_reference_and_preview_images(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reference, preview = self._images(Path(tmp))
            config = {
                "product_match_api_enabled": True,
                "product_match_api_base_url": "https://vision.example/v1",
                "product_match_api_model": "vision-model",
                "product_match_api_key_env": "TIKTOK_AUTO_PRODUCT_VISION_API_KEY",
                "product_match_min_confidence": 0.85,
            }
            response = {"choices": [{"message": {"content": '{"product_match":"pass","confidence":0.91,"reason":"matching package"}'}}]}
            with patch.dict(os.environ, {"TIKTOK_AUTO_PRODUCT_VISION_API_KEY": "test-key"}), patch(
                "src.video_analysis.urllib.request.urlopen", return_value=_Response(response)
            ) as urlopen:
                result = match_product_references("product", [reference], [preview], config)

            self.assertEqual(result["product_match"], "pass")
            request = urlopen.call_args.args[0]
            self.assertEqual(urlopen.call_args.kwargs["timeout"], 60)
            self.assertEqual(request.full_url, "https://vision.example/v1/chat/completions")
            body = json.loads(request.data.decode("utf-8"))
            image_urls = [item["image_url"]["url"] for item in body["messages"][1]["content"] if item["type"] == "image_url"]
            self.assertEqual(len(image_urls), 2)
            self.assertTrue(all(url.startswith("data:image/") for url in image_urls))
            self.assertNotIn("Cookie", request.headers)

    def test_studio_model_override_reaches_managed_product_transport(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reference, preview = self._images(root)
            config_path = root / "config.yaml"
            config_path.write_text(
                "product_match_api_enabled: true\nproduct_match_api_base_url: https://legacy.example/v1\n"
                "product_match_api_model: legacy-model\nmin_views: 12\n", encoding="utf-8",
            )
            secret = "studio-fixture-secret"
            environment = {
                "STUDIO_PRODUCT_API_KEY": secret,
                "STUDIO_COLLECTOR_MODEL_OVERRIDES": json.dumps({
                    "product_match_api_base_url": "https://new.example/v1",
                    "product_match_api_model": "new-model",
                    "product_match_api_key_env": "STUDIO_PRODUCT_API_KEY",
                    "min_views": 99,
                }),
            }
            body = {"product_match": "pass", "confidence": 0.91, "reason": f"matching package {secret}"}
            response = {"choices": [{"message": {"content": json.dumps(body)}}]}
            with patch.dict(os.environ, environment, clear=True), patch(
                "src.video_analysis._product_managed_open", return_value=_Response(response),
            ) as managed, patch("src.video_analysis.urllib.request.urlopen") as legacy:
                config = load_config(config_path)
                result = match_product_references("product", [reference], [preview], config)
            legacy.assert_not_called()
            request = managed.call_args.args[0]
            self.assertIsNone(managed.call_args.kwargs["timeout"])
            self.assertEqual(request.full_url, "https://new.example/v1/chat/completions")
            self.assertEqual(json.loads(request.data)["model"], "new-model")
            self.assertEqual(request.get_header("Authorization"), f"Bearer {secret}")
            self.assertEqual(result["reference_product_match_reason"], "matching package [REDACTED]")
            self.assertEqual(config["min_views"], 12)

    def test_low_confidence_never_allows_download_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reference, preview = self._images(Path(tmp))
            config = {
                "product_match_api_enabled": True,
                "product_match_api_base_url": "https://vision.example/v1",
                "product_match_api_model": "vision-model",
                "product_match_api_key_env": "TIKTOK_AUTO_PRODUCT_VISION_API_KEY",
                "product_match_min_confidence": 0.85,
            }
            response = {"choices": [{"message": {"content": '{"product_match":"pass","confidence":0.60,"reason":"too weak"}'}}]}
            with patch.dict(os.environ, {"TIKTOK_AUTO_PRODUCT_VISION_API_KEY": "test-key"}), patch(
                "src.video_analysis.urllib.request.urlopen", return_value=_Response(response)
            ):
                result = match_product_references("product", [reference], [preview], config)

            self.assertEqual(result["product_match"], "uncertain")
            self.assertEqual(result["reference_product_match_reason"], "confidence_below_threshold")

    def test_preview_capture_uses_rendered_video_rect_without_download(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            page = _PreviewPage()
            frames = capture_product_preview_frames(page, Path(tmp), "123", sample_count=3, wait_ms=1, min_file_bytes=1024)

            self.assertEqual(len(frames), 3)
            self.assertEqual(len(page.clips), 3)
            self.assertEqual(page.fractions, [0.0, 0.5, 1.0])
            self.assertTrue(all(frame.stat().st_size == 2048 for frame in frames))


    def test_legacy_middle_only_previews_are_not_reused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "123"
            root.mkdir()
            for index in range(3):
                (root / f"preview-{index + 1:02d}.jpg").write_bytes(b"old" * 1024)
            page = _PreviewPage()
            frames = capture_product_preview_frames(page, Path(tmp), "123", 3, 1, 1024)
            self.assertEqual(page.fractions, [0.0, 0.5, 1.0])
            self.assertTrue(all(frame.parent.name == "viewport-edge-head-v4" for frame in frames))
            self.assertTrue((root / "preview-01.jpg").exists())

    def test_nine_previews_include_one_second_and_both_edges(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            page = _PreviewPage()
            capture_product_preview_frames(page, Path(tmp), "123", 9, 1, 1024)
            self.assertEqual(len(page.fractions), 9)
            self.assertEqual(page.fractions[0], 0.0)
            self.assertAlmostEqual(page.fractions[1] * 35.0, 1.0)
            self.assertEqual(page.fractions[-1], 1.0)
            self.assertEqual(page.fractions, sorted(set(page.fractions)))

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for the browser selection regression")
    def test_offscreen_recommendation_cannot_replace_visible_source(self) -> None:
        harness = """
let scrolled=0;
const makeVideo=(left,top,width,height)=>({readyState:4,duration:35,currentTime:.05,
 videoWidth:720,videoHeight:1280,
 getBoundingClientRect:()=>({x:left,y:top,left,top,width,height,right:left+width,bottom:top+height}),
 scrollIntoView:()=>{scrolled++; throw Error('must not scroll a recommendation');}});
const offscreen=makeVideo(0,-1500,720,1280), onscreen=makeVideo(200,10,360,640);
global.innerWidth=1000;global.innerHeight=800;
global.getComputedStyle=()=>({display:'block',visibility:'visible',opacity:'1'});
global.document={querySelectorAll:()=>[offscreen,onscreen]};
const capture=SCRIPT;
capture({fraction:0,waitMs:1}).then(result=>console.log(JSON.stringify({result,scrolled})))
.catch(error=>{console.error(error);process.exitCode=1;});
""".replace("SCRIPT", _VIDEO_FRAME_SCRIPT)
        actual=json.loads(subprocess.run([shutil.which("node"), "-e", harness],
            check=True,capture_output=True,text=True,timeout=5).stdout)
        self.assertEqual(actual["result"]["rect"], {"x":200,"y":10,"width":360,"height":640})
        self.assertEqual(actual["scrolled"],0)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for the browser selection regression")
    def test_preview_waits_for_player_hydration_after_metrics(self) -> None:
        harness = """
const video = { readyState: 4, duration: 12, currentTime: .05, videoWidth: 720, videoHeight: 1280,
  getBoundingClientRect: () => ({left: 10, top: 10, right: 370, bottom: 650, width: 360, height: 640}) };
let mounted = false;
global.innerWidth = 1000; global.innerHeight = 800;
global.getComputedStyle = () => ({display: 'block', visibility: 'visible', opacity: '1'});
global.document = { querySelectorAll: () => mounted ? [video] : [] };
setTimeout(() => { mounted = true; }, 10);
const capture = SCRIPT;
capture({fraction: 0, waitMs: 1, playerWaitMs: 2500}).then(result => console.log(JSON.stringify(result)))
  .catch(error => { console.error(error); process.exitCode = 1; });
""".replace("SCRIPT", _VIDEO_FRAME_SCRIPT)
        result = json.loads(subprocess.run([shutil.which("node"), "-e", harness],
            check=True, capture_output=True, text=True, timeout=5).stdout)
        self.assertEqual(result["rect"]["width"], 360)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for the browser selection regression")
    def test_only_canvas_can_sample_a_unique_decoded_transparent_player(self) -> None:
        harness = """
const player = (left, top, opacity) => ({opacity, readyState: 4, duration: 12, currentTime: .05,
  videoWidth: 720, videoHeight: 1280,
  getBoundingClientRect: () => ({left, top, right: left+360, bottom: top+640, width: 360, height: 640}) });
const active = player(10, 10, '0'), offscreen = player(10, 1000, '1');
let players = [active, offscreen];
global.innerWidth = 1000; global.innerHeight = 800;
global.getComputedStyle = video => ({display:'block', visibility:'visible', opacity:video.opacity});
global.document = {querySelectorAll: () => players};
const capture = SCRIPT;
(async () => {
  const options = {fraction: 0, waitMs: 1};
  const screenshot = await capture(options);
  const canvas = await capture({...options, canvasPixels:true});
  players.push(player(410, 10, '0'));
  const ambiguous = await capture({...options, canvasPixels:true});
  console.log(JSON.stringify({screenshot, canvas, ambiguous}));
})().catch(error => {console.error(error); process.exitCode=1;});
""".replace("SCRIPT", _VIDEO_FRAME_SCRIPT)
        result = json.loads(subprocess.run([shutil.which("node"), "-e", harness],
            check=True, capture_output=True, text=True, timeout=5).stdout)
        self.assertEqual(result["screenshot"]["error"], "no_visible_video")
        self.assertEqual(result["canvas"]["rect"]["y"], 10)
        self.assertEqual(result["ambiguous"]["error"], "no_visible_video")

    def test_missing_player_is_reported_before_attempting_remaining_frames(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            page = _PreviewPage()
            with patch.object(page, "evaluate", return_value={"error": "no_visible_video"}) as evaluate:
                with self.assertRaises(ProductPreviewUnavailable):
                    capture_product_preview_frames(page, Path(tmp), "123", 9, 1500, 1024)
            evaluate.assert_called_once()
            self.assertEqual(page.clips, [])

    def test_single_preview_uses_middle_without_division_by_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            page = _PreviewPage()
            capture_product_preview_frames(page, Path(tmp), "123", 1, 1, 1024)
            self.assertEqual(page.fractions, [0.5])


if __name__ == "__main__":
    unittest.main()
