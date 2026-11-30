from __future__ import annotations

import json
import base64
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class DownloadQualityError(RuntimeError):
    def __init__(self, message: str, stale_path: Path | None = None):
        super().__init__(message)
        self.stale_path = stale_path


_SOURCE_POLICY = "page_playback_only"


@dataclass(frozen=True)
class _MediaCandidate:
    url: str
    source: str
    bitrate: int = 0
    width: int = 0
    height: int = 0


def _integer(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _urls(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if value.startswith("http") else []
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item.startswith("http")]


def _resolution(info: dict[str, Any], default_width: int, default_height: int) -> tuple[int, int]:
    width = _integer(info.get("Width") or info.get("width"))
    height = _integer(info.get("Height") or info.get("height"))
    if width and height:
        return width, height
    gear = str(info.get("GearName") or info.get("gearName") or "")
    match = re.search(r"(?:^|_)([0-9]{3,4})(?:_|$)", gear)
    if not match or not default_width or not default_height:
        return default_width, default_height
    short_side = int(match.group(1))
    if default_width <= default_height:
        return short_side, round(short_side * default_height / default_width)
    return round(short_side * default_width / default_height), short_side


def _page_candidates(page: Any, video_id: str) -> list[_MediaCandidate]:
    candidates: list[_MediaCandidate] = []
    seen: set[str] = set()

    def add(url: str, source: str, bitrate: int = 0, width: int = 0, height: int = 0) -> None:
        if url in seen or not url.startswith("http"):
            return
        seen.add(url)
        candidates.append(_MediaCandidate(url, source, bitrate, width, height))

    try:
        hydration = page.locator("#__UNIVERSAL_DATA_FOR_REHYDRATION__")
        if hydration.count():
            document = json.loads(hydration.first.text_content() or "{}")
            item = document["__DEFAULT_SCOPE__"]["webapp.video-detail"]["itemInfo"]["itemStruct"]
            if str(item.get("id")) == str(video_id):
                video = item.get("video") or {}
                default_width = _integer(video.get("width") or video.get("Width"))
                default_height = _integer(video.get("height") or video.get("Height"))
                for info in video.get("bitrateInfo") or []:
                    if not isinstance(info, dict):
                        continue
                    play_address = info.get("PlayAddr") or info.get("playAddr") or {}
                    if not isinstance(play_address, dict):
                        continue
                    width, height = _resolution(info, default_width, default_height)
                    bitrate = _integer(info.get("Bitrate") or info.get("bitrate"))
                    for url in _urls(play_address.get("UrlList") or play_address.get("urlList")):
                        add(url, "bitrate_info", bitrate, width, height)
                for url in _urls(video.get("playAddr")):
                    add(url, "page_playback", _integer(video.get("bitrate")), default_width, default_height)
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        pass

    if not candidates:
        try:
            for url in page.locator("video").evaluate_all("els => els.map(e => e.currentSrc || e.src).filter(Boolean)"):
                if isinstance(url, str):
                    add(url, "current_playback")
        except Exception:
            pass

    if not candidates:
        html = page.content()
        pos = html.rfind(f'"id":"{video_id}"')
        if pos < 0:
            pos = html.rfind(video_id)
        if pos >= 0:
            window = html[pos : pos + 150_000]
            for key in ('"playAddr":"', '"UrlList":["'):
                key_pos = window.find(key)
                if key_pos < 0:
                    continue
                start = key_pos + len(key)
                raw = window[start : window.find('"', start)]
                add(raw.replace("\\u002F", "/").replace("\\u003D", "=").replace("\\u0026", "&"), "page_playback")

    return sorted(
        candidates,
        key=lambda candidate: (
            min(candidate.width, candidate.height),
            max(candidate.width, candidate.height),
            candidate.bitrate,
            {"bitrate_info": 2, "page_playback": 1}.get(candidate.source, 0),
        ),
        reverse=True,
    )


def _media_url(page: Any, video_id: str) -> str | None:
    candidates = _page_candidates(page, video_id)
    return candidates[0].url if candidates else None


def probe_video_quality(path: Path) -> dict[str, int]:
    if shutil.which("ffprobe") is None:
        raise RuntimeError("ffprobe is required for download quality verification")
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height,bit_rate",
            "-show_entries",
            "format=bit_rate",
            "-of",
            "json",
            str(path),
        ],
        check=True,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    data = json.loads(result.stdout)
    streams = data.get("streams") or []
    stream = streams[0] if streams and isinstance(streams[0], dict) else {}
    format_data = data.get("format") if isinstance(data.get("format"), dict) else {}
    return {
        "width": _integer(stream.get("width")),
        "height": _integer(stream.get("height")),
        "video_bitrate": _integer(stream.get("bit_rate") or format_data.get("bit_rate")),
    }


def _meets_quality(quality: dict[str, int], min_short_side: int, min_long_side: int, min_video_bitrate: int) -> bool:
    width = quality["width"]
    height = quality["height"]
    return (
        min(width, height) >= max(0, min_short_side)
        and max(width, height) >= max(0, min_long_side)
        and quality["video_bitrate"] >= max(0, min_video_bitrate)
    )


def _quality_text(quality: dict[str, int]) -> str:
    return f"{quality['width']}x{quality['height']} bitrate={quality['video_bitrate']}"


def _reusable_download(path: Path) -> bool:
    try:
        metadata = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return False
    return isinstance(metadata, dict) and metadata.get("source_policy") == _SOURCE_POLICY


def _fetch(page: Any, url: str, target: Path, timeout_s: int) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": page.url})
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response, target.open("wb") as handle:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                handle.write(chunk)
    except urllib.error.HTTPError as exc:
        if exc.code != 403:
            raise
        result = page.evaluate(
            """async ({url, timeout}) => {
                const controller = new AbortController();
                const timer = setTimeout(() => controller.abort(), timeout * 1000);
                try {
                    const response = await fetch(url, {credentials: `include`, signal: controller.signal});
                    if (!response.ok) throw new Error(`HTTP ${response.status}`);
                    const bytes = new Uint8Array(await response.arrayBuffer());
                    let binary = ``;
                    const chunk = 0x8000;
                    for (let i = 0; i < bytes.length; i += chunk) {
                        binary += String.fromCharCode(...bytes.subarray(i, i + chunk));
                    }
                    return {length: bytes.length, base64: btoa(binary)};
                } finally { clearTimeout(timer); }
            }""",
            {"url": url, "timeout": timeout_s},
        )
        target.write_bytes(base64.b64decode(result["base64"]))


def download_video(
    page: Any,
    video_id: str,
    output_dir: str | Path,
    timeout_s: int,
    retries: int,
    retry_backoff_s: float,
    min_file_bytes: int,
    min_short_side: int = 0,
    min_long_side: int = 0,
    min_video_bitrate: int = 0,
) -> Path:
    candidates = _page_candidates(page, video_id)
    if not candidates:
        raise RuntimeError("no page playback media URL exposed by the loaded TikTok page")
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / f"{video_id}.mp4"
    temporary = target.with_suffix(".part")
    minimum = max(0, min_file_bytes)
    stale_path: Path | None = None
    if target.exists():
        if target.stat().st_size >= minimum:
            quality = probe_video_quality(target)
            if _meets_quality(quality, min_short_side, min_long_side, min_video_bitrate) and _reusable_download(target):
                return target
        stale_path = target

    failures: list[str] = []
    for candidate in candidates:
        if candidate.width and candidate.height and not _meets_quality(
            {"width": candidate.width, "height": candidate.height, "video_bitrate": max(candidate.bitrate, min_video_bitrate)},
            min_short_side,
            min_long_side,
            0,
        ):
            failures.append(f"{candidate.source} declared {candidate.width}x{candidate.height}")
            continue
        for attempt in range(max(0, retries) + 1):
            try:
                temporary.unlink(missing_ok=True)
                _fetch(page, candidate.url, temporary, timeout_s)
                if temporary.stat().st_size < minimum:
                    raise RuntimeError("downloaded media is empty or truncated")
                quality = probe_video_quality(temporary)
                if not _meets_quality(quality, min_short_side, min_long_side, min_video_bitrate):
                    failures.append(f"{candidate.source} {_quality_text(quality)}")
                    temporary.unlink(missing_ok=True)
                    break
                temporary.replace(target)
                return target
            except Exception as exc:
                temporary.unlink(missing_ok=True)
                if attempt >= max(0, retries):
                    failures.append(f"{candidate.source} {type(exc).__name__}")
                else:
                    time.sleep(max(0.0, retry_backoff_s) * (attempt + 1))
    required = f"short_side>={min_short_side}, long_side>={min_long_side}, bitrate>={min_video_bitrate}"
    detail = "; ".join(dict.fromkeys(failures)) or "no candidate passed verification"
    raise DownloadQualityError(f"page playback media did not meet {required}: {detail}", stale_path)


def write_download_metadata(
    path: Path,
    *,
    keyword: str,
    video_id: str,
    url: str,
    likes: int,
    views: int,
    quality: dict[str, int] | None = None,
    source_policy: str = _SOURCE_POLICY,
    source_type: str = "",
    source_label: str = "",
    authorization_reference: str = "",
    watermark_attestation: str = "",
    source_fingerprint: str = "",
    source_sha256: str = "",
) -> None:
    metadata = path.with_suffix(".json")
    metadata.write_text(
        json.dumps(
            {
                "keyword": keyword,
                "video_id": video_id,
                "url": url,
                "likes": likes,
                "views": views,
                "path": str(path),
                "quality": quality or {},
                "source_policy": source_policy,
                "source_type": source_type,
                "source_label": source_label,
                "authorization_reference": authorization_reference,
                "watermark_attestation": watermark_attestation,
                "source_fingerprint": source_fingerprint,
                "source_sha256": source_sha256,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
