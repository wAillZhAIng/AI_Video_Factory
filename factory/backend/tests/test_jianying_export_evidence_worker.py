"""Executable boundary for receipt evidence emitted after a Jianying export."""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from app.config import Settings
from app.integrations.asset_registry import probe_media


WORKER = Path(__file__).parents[1] / "app/integrations/jianying_export_evidence_worker.py"


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "Local FFmpeg is required")
class JianyingExportEvidenceWorkerTests(unittest.TestCase):
    def test_lossless_pair_produces_independent_clock_and_pixel_evidence(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            rgb, alpha = directory / "RGB.mkv", directory / "Alpha.mkv"
            subprocess.run([
                "ffmpeg", "-n", "-v", "error", "-f", "lavfi", "-i",
                "testsrc2=s=64x48:r=30000/1001", "-frames:v", "7", "-c:v", "ffv1",
                "-pix_fmt", "gbrp16le", str(rgb),
            ], check=True, capture_output=True, timeout=30)
            subprocess.run([
                "ffmpeg", "-n", "-v", "error", "-f", "lavfi", "-i",
                "nullsrc=s=64x48:r=30000/1001,format=gray16le,geq=lum='if(lt(X,32),0,65535)'",
                "-frames:v", "7", "-c:v", "ffv1", "-pix_fmt", "gray16le", str(alpha),
            ], check=True, capture_output=True, timeout=30)

            process = subprocess.run([
                str(Settings().quality_python), "-B", str(WORKER), "--directory", str(directory),
            ], capture_output=True, text=True, timeout=90)
            self.assertEqual(process.returncode, 0, process.stderr)

            media = probe_media(rgb, count_frames=True)
            hashes = json.loads((directory / "frame_hashes.json").read_text())
            mapping = json.loads((directory / "time_mapping.json").read_text())
            receipt = json.loads((directory / "import_evidence.json").read_text())
            self.assertEqual((len(hashes["rgb"]), len(hashes["alpha"])), (7, 7))
            self.assertEqual(mapping["normalized_to_source_frame"], list(range(7)))
            self.assertEqual(receipt["media"]["frame_count"], media["frame_count"])
            self.assertTrue(receipt["presentation_timestamps_verified"])
            self.assertEqual(receipt["cutout_inference_executions"], 0)


if __name__ == "__main__":
    unittest.main()
