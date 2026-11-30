from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path


def load_config(path: Path) -> dict:
    result = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, value = line.split(":", 1)
        value = value.split(" #", 1)[0].strip().strip("\"'")
        if value.lower() in {"true", "false"}:
            value = value.lower() == "true"
        else:
            try:
                value = float(value) if "." in value else int(value)
            except ValueError:
                pass
        result[key.strip()] = value
    return result


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".part")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def file_hash(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def safe_name(value: str) -> str:
    name = re.sub(r"[^\w\-\u3400-\u9fff]+", "_", value).strip("._")[:70] or "unknown"
    # Keep different original names distinct after filesystem normalization.
    return name + "_" + hashlib.sha256(value.encode()).hexdigest()[:8]


def command(args: list[str]) -> str:
    result = subprocess.run(args, text=True, capture_output=True, check=False)
    if result.returncode:
        raise RuntimeError(f"{Path(args[0]).name} failed: {result.stderr[-1000:]}")
    return result.stdout


def probe(path: Path) -> dict:
    data = json.loads(command(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)]))
    video = next(stream for stream in data["streams"] if stream["codec_type"] == "video")
    numerator, denominator = video["r_frame_rate"].split("/")
    fps = float(numerator) / float(denominator)
    average_numerator, average_denominator = video.get("avg_frame_rate", video["r_frame_rate"]).split("/")
    average_fps = float(average_numerator) / float(average_denominator) if float(average_denominator) else fps
    duration = float(video.get("duration") or data["format"]["duration"])
    return {"width": int(video["width"]), "height": int(video["height"]), "fps": fps, "average_fps": average_fps,
            "frames": int(video.get("nb_frames") or round(duration * fps)), "duration": duration,
            "audio": any(s["codec_type"] == "audio" for s in data["streams"])}
