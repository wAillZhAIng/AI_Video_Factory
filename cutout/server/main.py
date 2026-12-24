#!/usr/bin/env python3
"""Jianying-only cutout service.

The service deliberately has one production route:

``verified Factory original -> Jianying smart/fine UI -> 600-second export
 -> source-bound alpha quality gate -> automatic Factory handoff``.

There is no second cutout engine or interactive correction route in this
process.  Historical queue rows are retained by ``MattingQueue`` as inert
recovery records rather than being replayed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:  # Package launch (``python -m server.backend_entry``).
    from .handoff import HandoffStore, default_inbox_path, sha256
    from .matting_queue import DIRECT_OPEN_DRAFT_RECEIPT_STRATEGY, DIRECT_OPEN_DRAFT_RECEIPT_V3_STRATEGY, MattingQueue
    from .media_timeline import has_alpha_channel as _has_alpha_channel
except ImportError:  # Direct test/standalone launch (``python server/main.py``).
    from handoff import HandoffStore, default_inbox_path, sha256
    from matting_queue import DIRECT_OPEN_DRAFT_RECEIPT_STRATEGY, DIRECT_OPEN_DRAFT_RECEIPT_V3_STRATEGY, MattingQueue
    from media_timeline import has_alpha_channel as _has_alpha_channel


WORKBENCH_ROOT = Path(__file__).resolve().parents[2]
# These are fixed protocol roots.  An environment override would let the
# Factory health probe and the packet watcher observe different workspaces.
DATA = (WORKBENCH_ROOT / ".runtime" / "cutout").resolve()
CANONICAL_APPROVED_ROOT = (WORKBENCH_ROOT / ".runtime" / "approved").resolve()
MEDIA = DATA / "media"
JOBS_DIR = DATA / "jobs"
FFMPEG = os.environ.get("VIDEOSTUDIO_FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("VIDEOSTUDIO_FFPROBE", "ffprobe")
WEB = None

JIAN_YING_MODE = "jianying-fine"
JIAN_YING_ALPHA_SOURCES = {
    "jianying_embedded_alpha",
    "jianying_pixel_mask",
    "jianying_native_export_alpha",
}
AUTO_REVIEW_SCHEMA = "videofusion.person-automatic-review.v1"
AUTO_POLICY_ID = "jianying-fine-export-v1"
MAX_JSON = 2 * 1024 * 1024
MAX_SOURCE_BYTES = 2 * 1024 * 1024 * 1024
_MATTE_RESULT_MIME_TYPES = {".mov": "video/quicktime"}

media: dict[str, dict] = {}
jobs: dict[str, dict] = {}
lock = threading.RLock()
matting_queue: MattingQueue | None = None
handoff_store: HandoffStore | None = None
handoff_manifest_mtime = None
handoff_sync_lock = threading.Lock()
handoff_active_media: set[str] = set()


class RequestError(Exception):
    """A safe, request-visible protocol error."""


def service_roots() -> dict[str, str]:
    """Return the immutable roots advertised to the Factory source queue."""
    return {
        "data_root": str(DATA),
        "approved_root": str(CANONICAL_APPROVED_ROOT),
        "matting_mode": JIAN_YING_MODE,
    }


def _load_jianying_module():
    if __package__:
        from . import jianying_ui_matting
        return jianying_ui_matting
    import jianying_ui_matting
    return jianying_ui_matting


def _jianying_engine_contract() -> dict:
    """Report only Jianying UI execution readiness; never select a fallback."""
    problems: list[str] = []
    module = None
    try:
        module = _load_jianying_module()
    except Exception as exc:  # Import errors must make admission fail closed.
        problems.append(f"剪映精细抠像执行器不可加载：{type(exc).__name__}: {exc}")

    runner = module is not None and callable(getattr(module, "run_jianying_fine_ui", None))
    automation = sys.platform == "darwin" and bool(shutil.which("osascript"))
    if sys.platform != "darwin":
        problems.append("剪映桌面自动化仅支持 macOS。")
    elif not runner:
        problems.append("剪映精细抠像执行器不可用。")
    elif not automation:
        problems.append("缺少 macOS osascript。")

    capability = None
    if module is not None:
        reporter = getattr(module, "production_capabilities", None)
        try:
            capability = reporter() if callable(reporter) else getattr(module, "PRODUCTION_CAPABILITIES", None)
        except Exception as exc:
            problems.append(f"剪映生产能力核验失败：{type(exc).__name__}: {exc}")
    alpha = capability.get("alpha") if isinstance(capability, dict) else None
    alpha_ready = (
        isinstance(alpha, dict)
        and alpha.get("verified") is True
        and alpha.get("source") in JIAN_YING_ALPHA_SOURCES
    )
    profile = capability.get("export_profile") if isinstance(capability, dict) else None
    profile_ready = (
        isinstance(profile, dict)
        and profile.get("verified") is True
        and profile.get("ultra_clear") is True
        and "1080p" in str(profile.get("resolution") or "").casefold().replace(" ", "")
        and str(profile.get("frame_rate") or "").strip().casefold() in {"60", "60fps", "60 fps", "60帧"}
    )
    if not alpha_ready:
        problems.append("尚未验证来自剪映真实 Alpha 或逐像素蒙版的透明度输出。")

    ready = bool(runner and automation and alpha_ready)
    reason = (
        "剪映 RPA 可入队；精细抠像启动后 10 分钟自动导出，并逐任务核验导出规格与 Alpha。"
        if ready
        else " ".join(dict.fromkeys(problems)) or "剪映精细抠像尚未就绪。"
    )
    return {
        "id": "jianying-ui-rpa",
        "display_name": "剪映专业版智能抠像（精细）",
        "implementation": "server.jianying_ui_matting.run_jianying_fine_ui",
        "ready": ready,
        "execution_ready": ready,
        "independent": True,
        "production_safe": False,
        "review_required": False,
        "automatic_handoff_after_alpha_quality_gate": True,
        "fallback_allowed": False,
        "app_accessible": None,
        "app_accessibility_probe": "deferred_to_job_execution",
        "export_profile_ready": profile_ready,
        "alpha_source_ready": alpha_ready,
        "fine_status": "unverified",
        "parity_status": "unverified",
        "reason": reason,
        "capability_receipt": capability if isinstance(capability, dict) else None,
    }


def cutout_engine_status() -> dict:
    backend = _jianying_engine_contract()
    return {
        **backend,
        "backend": dict(backend),
        "requested_backend": dict(backend),
        "fallback_backend": None,
        "automatic_matting_mode": JIAN_YING_MODE,
    }


def health_payload() -> dict:
    engine = cutout_engine_status()
    return {
        "ok": True,
        "cutout_only": True,
        **service_roots(),
        "engine": engine,
        "capabilities": {
            "local_ai": False,
            "local_review": False,
            "native_smart": False,
            "native_custom": False,
            "jianying_fine": bool(engine.get("execution_ready")),
        },
    }


def _probe_verified_video(path: Path, name: str | None = None) -> dict:
    """Read minimal original-video metadata without opening any cutout engine."""
    try:
        completed = subprocess.run(
            [
                str(FFPROBE), "-v", "error", "-show_entries",
                "format=duration:stream=codec_type,codec_name,width,height,avg_frame_rate",
                "-of", "json", str(path),
            ],
            check=True, capture_output=True, text=True, timeout=90,
        )
        payload = json.loads(completed.stdout)
        streams = payload.get("streams") or []
        video = next(
            (stream for stream in streams if stream.get("codec_type") == "video"
             and stream.get("width") and stream.get("height")),
            None,
        )
        duration = float((payload.get("format") or {}).get("duration") or 0)
        if video is None or not math.isfinite(duration) or not 0 < duration < 86400:
            raise ValueError("not a playable video")
        fps_num = fps_den = None
        raw_rate = str(video.get("avg_frame_rate") or "")
        if "/" in raw_rate:
            numerator, denominator = raw_rate.split("/", 1)
            numerator, denominator = int(numerator), int(denominator)
            if numerator > 0 and denominator > 0:
                fps_num, fps_den = numerator, denominator
        return {
            "type": "video",
            "duration": duration,
            "width": int(video["width"]),
            "height": int(video["height"]),
            "fps_num": fps_num,
            "fps_den": fps_den,
            "has_audio": any(stream.get("codec_type") == "audio" for stream in streams),
            "mime_type": mimetypes.guess_type(name or path.name)[0] or "video/mp4",
        }
    except (OSError, subprocess.CalledProcessError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        raise RequestError("无法识别已核验的原始视频。") from exc


def save_media_index() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    target = DATA / "media.json"
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(json.dumps(media, ensure_ascii=False), encoding="utf-8")
    temporary.replace(target)


def import_media_path(source: Path, *, handoff_id=None, expected_sha256=None) -> dict:
    """Copy one Factory-verified original into the canonical queue root."""
    source = Path(source).resolve(strict=True)
    if not source.is_file() or source.is_symlink() or source.stat().st_size > MAX_SOURCE_BYTES:
        raise RequestError("交接视频不存在、不是常规文件或超过 2 GB。")
    digest = expected_sha256 or sha256(source)
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise RequestError("交接视频哈希无效。")
    with lock:
        existing = next(
            (
                item for item in media.values()
                if item.get("type") == "video"
                and item.get("sha256") == digest
                and item.get("handoff_id") == handoff_id
                and (MEDIA / str(item.get("id") or "")).is_file()
            ),
            None,
        )
        if existing:
            return dict(existing)

    MEDIA.mkdir(parents=True, exist_ok=True)
    media_id = uuid.uuid4().hex
    temporary = MEDIA / f"{media_id}.upload"
    destination = MEDIA / media_id
    try:
        with source.open("rb") as reader, temporary.open("xb") as writer:
            shutil.copyfileobj(reader, writer, length=1024 * 1024)
        if sha256(temporary) != digest:
            raise RequestError("采集视频在导入期间发生变化。")
        metadata = _probe_verified_video(temporary, source.name)
        metadata.update(id=media_id, name=source.name[:255], sha256=digest, handoff_id=handoff_id)
        temporary.replace(destination)
        with lock:
            media[media_id] = metadata
            try:
                save_media_index()
            except OSError:
                media.pop(media_id, None)
                destination.unlink(missing_ok=True)
                raise
        return dict(metadata)
    finally:
        temporary.unlink(missing_ok=True)


def _manifest_stamp(path: Path | None):
    if path is None:
        return None
    try:
        stat = path.stat()
        return stat.st_mtime_ns, stat.st_size
    except FileNotFoundError:
        return None


def sync_handoff_media(force: bool = False) -> list[dict]:
    """Import only current, HandoffStore-verified Factory source rows."""
    global handoff_manifest_mtime, handoff_active_media
    if handoff_store is None:
        return []
    with handoff_sync_lock:
        marker = (
            _manifest_stamp(handoff_store.inbox_path),
            _manifest_stamp(getattr(handoff_store, "operator_path", None)),
        )
        if not force and marker == handoff_manifest_mtime:
            return []
        imported: list[dict] = []
        failed = False
        try:
            entries = handoff_store.entries()
        except ValueError:
            raise RequestError("已核验原片清单不可读取。")
        for entry in entries:
            try:
                item = import_media_path(
                    Path(entry["source_video"]),
                    handoff_id=entry["handoff_id"],
                    expected_sha256=entry["source_sha256"],
                )
            except (OSError, RequestError, KeyError, ValueError):
                failed = True
                continue
            with lock:
                current = media[item["id"]]
                current.update({
                    key: entry.get(key)
                    for key in (
                        "handoff_id", "country", "keyword", "context_id", "video_id",
                        "video_url", "author", "source_sha256", "authorization", "screening",
                        "reference_images",
                    )
                })
                imported.append(dict(current))
        if imported:
            with lock:
                save_media_index()
        handoff_active_media = {item["id"] for item in imported}
        if not failed:
            handoff_manifest_mtime = marker
        return imported


def watch_handoff_media(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            sync_handoff_media()
        except (OSError, RequestError, ValueError) as exc:
            print(f"VideoFusion 已核验素材同步暂不可用：{exc}", flush=True)
        stop.wait(10)


def load_media_index() -> None:
    try:
        payload = json.loads((DATA / "media.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(payload, dict):
        return
    for media_id, item in payload.items():
        if (
            isinstance(item, dict)
            and re.fullmatch(r"[0-9a-f]{32}", str(media_id))
            and item.get("type") == "video"
            and (MEDIA / media_id).is_file()
        ):
            media[media_id] = dict(item)


def get_item(media_id: str) -> dict:
    if not isinstance(media_id, str) or not re.fullmatch(r"[0-9a-f]{32}", media_id):
        raise RequestError("媒体编号无效。")
    with lock:
        item = media.get(media_id)
    if not item or not (MEDIA / media_id).is_file():
        raise RequestError("媒体不存在，请重新同步已核验原片。")
    return dict(item)


def _job_result_path(job_id: str, job: dict | None = None) -> Path | None:
    if not isinstance(job_id, str) or not re.fullmatch(r"[0-9a-f]{32}", job_id):
        return None
    job_dir = JOBS_DIR / job_id
    try:
        if job_dir.is_symlink() or not job_dir.is_dir():
            return None
        recorded = (job or {}).get("result_path")
        candidate = job_dir / "result.mov" if recorded is None else Path(str(recorded)).expanduser()
        if not candidate.is_absolute():
            candidate = job_dir / candidate
        if candidate.is_symlink() or candidate.suffix.lower() != ".mov":
            return None
        resolved = candidate.resolve(strict=True)
        if resolved.parent != job_dir.resolve(strict=True) or not resolved.is_file() or resolved.stat().st_size <= 0:
            return None
        return resolved
    except (OSError, RuntimeError, ValueError):
        return None


def _matte_result_metadata(result_path: Path, *, result_format=None, result_video_codec=None) -> dict:
    result = Path(result_path).resolve(strict=True)
    if result.suffix.lower() != ".mov":
        raise ValueError("JIAN_YING_RESULT_FORMAT_UNVERIFIED")
    return {
        "result_path": str(result),
        "result_extension": ".mov",
        "result_container": "mov",
        "result_mime_type": _MATTE_RESULT_MIME_TYPES[".mov"],
        "result_format": result_format or "mov-prores-4444-alpha",
        "result_video_codec": result_video_codec or "prores_ks",
    }


def _pixel_mask_quality_report(timing: dict) -> dict | None:
    """Translate complete Jianying pixel-mask evidence into a gate report.

    A native export or sampled alpha evidence cannot prove a complete sequence,
    so it intentionally fails closed for automatic background handoff.
    """
    if not isinstance(timing, dict) or timing.get("alpha_source") != "jianying_pixel_mask":
        return None
    evidence = timing.get("pixel_mask_evidence")
    if not isinstance(evidence, dict):
        return None
    try:
        frames = int(evidence["mask_frames"])
        coverage = float(evidence["mean_foreground_coverage"])
        transparent = int(evidence["transparent_frames"])
        opaque = int(evidence["opaque_frames"])
    except (KeyError, TypeError, ValueError):
        return None
    if (
        frames <= 0 or not math.isfinite(coverage) or not 0 <= coverage <= 1
        or not 0 <= transparent <= frames or not 0 <= opaque <= frames
        or not isinstance(evidence.get("mask_sha256"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", evidence["mask_sha256"])
        or evidence.get("source_sha256") != timing.get("timeline_source_sha256")
    ):
        return None
    return {
        "schema": "videofusion.alpha-quality-report.v1",
        "frames": frames,
        "mean_foreground_coverage": coverage,
        "findings": [
            {"code": "nearly_transparent", "samples": transparent},
            {"code": "nearly_opaque", "samples": opaque},
        ],
        "evidence": {
            "mask_sha256": evidence["mask_sha256"],
            "mask_width": evidence.get("mask_width"),
            "mask_height": evidence.get("mask_height"),
            "mask_fps": evidence.get("mask_fps"),
        },
    }


def _extreme_alpha_quality(timing: dict) -> dict:
    report = timing.get("quality_report") if isinstance(timing, dict) else None
    if not isinstance(report, dict) or not isinstance(report.get("findings"), list):
        return {"available": False, "transparent_frames": 0, "opaque_frames": 0}
    transparent = opaque = 0
    for finding in report["findings"]:
        if not isinstance(finding, dict):
            continue
        try:
            samples = max(0, int(finding.get("samples") or 0))
        except (TypeError, ValueError):
            continue
        if finding.get("code") == "nearly_transparent":
            transparent += samples
        elif finding.get("code") == "nearly_opaque":
            opaque += samples
    return {"available": True, "transparent_frames": transparent, "opaque_frames": opaque}


def alpha_quality_gate(timing: dict) -> dict:
    """Fail closed unless the complete Jianying alpha sequence is plausible."""
    report = timing.get("quality_report") if isinstance(timing, dict) else None
    if not isinstance(report, dict):
        return {
            "status": "unknown", "passed": None,
            "reason": "缺少完整逐帧 Alpha 质量报告；不会自动交接背景生产。",
        }
    try:
        frames = int(report.get("frames") or 0)
        coverage = float(report["mean_foreground_coverage"])
    except (TypeError, ValueError, KeyError):
        frames, coverage = 0, float("nan")
    if frames <= 0 or not math.isfinite(coverage) or not 0 <= coverage <= 1:
        return {
            "status": "unknown", "passed": None,
            "reason": "逐帧 Alpha 质量报告字段无效；不会自动交接背景生产。",
        }
    extremes = _extreme_alpha_quality({"quality_report": report})
    transparent = min(frames, extremes["transparent_frames"])
    opaque = min(frames, extremes["opaque_frames"])
    threshold = math.ceil(frames * 0.5)
    problems = []
    if transparent >= threshold:
        problems.append(f"近全透明帧 {transparent}/{frames}（{transparent / frames:.1%}）")
    if opaque >= threshold:
        problems.append(f"近全不透明帧 {opaque}/{frames}（{opaque / frames:.1%}）")
    base = {
        "frames": frames,
        "mean_foreground_coverage": coverage,
        "transparent_frames": transparent,
        "opaque_frames": opaque,
    }
    if problems:
        return {
            **base,
            "status": "blocked",
            "passed": False,
            "reason": "；".join(problems) + "；结果保留，但不会自动交接背景生产。",
        }
    return {
        **base,
        "status": "passed",
        "passed": True,
        "reason": "完整 Jianying 像素蒙版未出现覆盖半数时长的全透明或全不透明异常；允许自动背景交接。",
    }


def _verified_jianying_export_profile(
    export: dict | None,
    *,
    source_width: int | None = None,
    source_height: int | None = None,
) -> bool:
    """Require named UI readback and actual orientation-aware 1080P/60 output."""
    if not isinstance(export, dict):
        return False
    settings = export.get("profile_settings")
    if not isinstance(settings, dict) or settings.get("ultra_clear") is not True:
        return False
    controls = settings.get("controls")
    if not isinstance(controls, dict) or any(not str(controls.get(key) or "").strip() for key in (
        "ultra_clear", "resolution", "frame_rate",
    )):
        return False
    try:
        width, height = int(export["width"]), int(export["height"])
        fps, average_fps = float(export["fps"]), float(export["avg_fps"])
        duration, expected = float(export["duration"]), float(export["expected_duration"])
        delta, tolerance = float(export["duration_delta"]), float(export["duration_tolerance"])
    except (KeyError, TypeError, ValueError):
        return False
    resolution = str(settings.get("resolution") or "").casefold().replace(" ", "")
    rate = str(settings.get("frame_rate") or "").casefold().replace("fps", "").replace("帧", "").strip()
    try:
        ui_rate_ok = float(rate) == 60.0
    except ValueError:
        ui_rate_ok = False
    dims_ok = (width, height) in {(1920, 1080), (1080, 1920)}
    if not dims_ok:
        sw = source_width if source_width is not None else export.get("source_width")
        sh = source_height if source_height is not None else export.get("source_height")
        try:
            sw_i, sh_i = int(sw or 0), int(sh or 0)
        except (TypeError, ValueError):
            sw_i, sh_i = 0, 0
        if sw_i > 0 and sh_i > 0:
            if sw_i > sh_i:
                exp_w = max(2, int(round(sw_i * (1080.0 / sh_i) / 2.0)) * 2)
                exp_h = 1080
            else:
                exp_w = 1080
                exp_h = max(2, int(round(sh_i * (1080.0 / sw_i) / 2.0)) * 2)
            dims_ok = abs(width - exp_w) <= 2 and abs(height - exp_h) <= 2
    return (
        dims_ok
        and abs(fps - 60.0) <= 0.01
        and abs(average_fps - 60.0) <= 0.01
        and duration > 0 and expected > 0 and delta <= tolerance
        and "1080p" in resolution and ui_rate_ok
    )


def matting_job(job_id: str, media_id: str, options: dict | None = None) -> None:
    """Run the one source-bound Jianying job and persist its gate evidence."""
    job_dir = JOBS_DIR / job_id
    progress_state = {"percent": 0, "frames": 0}
    try:
        if (options or {}).get("mode") != JIAN_YING_MODE:
            raise RequestError("JIAN_YING_MODE_REQUIRED")
        engine = cutout_engine_status()
        if not engine.get("execution_ready"):
            raise RequestError("JIAN_YING_ENGINE_UNAVAILABLE: " + str(engine.get("reason") or ""))
        item = get_item(media_id)
        source_hash = item.get("source_sha256") or item.get("sha256")
        if not isinstance(source_hash, str) or sha256(MEDIA / media_id) != source_hash:
            raise RequestError("JIAN_YING_SOURCE_HASH_MISMATCH")
        job_dir.mkdir(parents=True, exist_ok=True)
        with lock:
            jobs[job_id].update(status="rendering", message="正在导入原片并启动剪映智能抠像 · 精细")

        def update(progress: int, frames: int) -> None:
            progress_state.update(percent=int(progress), frames=int(frames))
            if progress < 25:
                message = "正在导入原片并启动剪映智能抠像 · 精细"
            elif progress < 80:
                message = "剪映精细抠像已启动；将在启动后 10 分钟自动导出"
            else:
                message = "剪映已导出，正在核验完整 Alpha 像素蒙版"
            with lock:
                jobs[job_id].update(progress=int(progress), message=message)

        timing = _load_jianying_module().run_jianying_fine_ui(
            MEDIA / media_id,
            job_dir / "result.mov",
            ffmpeg=FFMPEG,
            ffprobe=FFPROBE,
            progress=update,
        )
        if timing.get("timeline_import_verified") is not True:
            raise RequestError("JIAN_YING_TIMELINE_SOURCE_UNVERIFIED")
        if timing.get("timeline_source_sha256") != source_hash:
            raise RequestError("JIAN_YING_TIMELINE_SOURCE_HASH_MISMATCH")
        if timing.get("alpha_verified") is not True or timing.get("alpha_source") not in JIAN_YING_ALPHA_SOURCES:
            raise RequestError("JIAN_YING_ALPHA_UNVERIFIED")
        if not _verified_jianying_export_profile(
            timing.get("jianying_export_validation"),
            source_width=timing.get("timeline_source_width"),
            source_height=timing.get("timeline_source_height"),
        ):
            raise RequestError("JIAN_YING_EXPORT_PROFILE_UNVERIFIED")
        result = job_dir / "result.mov"
        if not result.is_file() or result.stat().st_size <= 0:
            raise RequestError("JIAN_YING_ALPHA_RESULT_MISSING")
        if not _has_alpha_channel(result, FFPROBE):
            raise RequestError("JIAN_YING_RESULT_HAS_NO_ALPHA")
        if timing.get("result_format") not in (None, "mov-prores-4444-alpha"):
            raise RequestError("JIAN_YING_RESULT_FORMAT_UNVERIFIED")
        if timing.get("result_mime_type") not in (None, "video/quicktime"):
            raise RequestError("JIAN_YING_RESULT_FORMAT_UNVERIFIED")
        quality_report = _pixel_mask_quality_report(timing)
        if quality_report is None:
            raise RequestError("JIAN_YING_ALPHA_QUALITY_EVIDENCE_MISSING")
        timing["quality_report"] = quality_report
        timing["export_profile_verified"] = True
        timing["backend_contract"] = {
            "schema": "videofusion.matting-backend.v1",
            "engine_id": "jianying-ui-rpa",
            "implementation": "server.jianying_ui_matting.run_jianying_fine_ui",
            "execution_ready": True,
            "review_required": False,
            "automatic_handoff_after_alpha_quality_gate": True,
            "fallback_allowed": False,
            "alpha_source": timing["alpha_source"],
            "export_profile_verified": True,
        }
        gate = alpha_quality_gate(timing)
        timing["acceptance_gate"] = gate
        result_metadata = _matte_result_metadata(
            result,
            result_format=timing.get("result_format"),
            result_video_codec=timing.get("result_video_codec"),
        )
        result_hash = sha256(result)
        metadata = {
            "id": job_id,
            "kind": "matting",
            "media_id": media_id,
            "media_sha256": source_hash,
            "source_name": item.get("name", "剪映抠像结果"),
            "source_timings": timing,
            "options": {"mode": JIAN_YING_MODE},
            "quality_gate": gate,
            "result_sha256": result_hash,
            **result_metadata,
        }
        (job_dir / "timing.json").write_text(json.dumps(timing, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary = job_dir / "job.json.tmp"
        temporary.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(job_dir / "job.json")
        message = (
            "剪映精细抠像、1080P/60 导出与 Alpha 质量门禁完成，等待自动背景交接"
            if gate.get("passed") is True
            else "剪映精细抠像已完成，但 Alpha 质量门禁未通过；不会自动交接背景生产"
        )
        with lock:
            jobs[job_id].update(
                status="done", progress=100, message=message, timings=timing,
                quality_gate=gate, media_id=media_id, media_sha256=source_hash,
                source_name=metadata["source_name"], source_timings=timing,
                options={"mode": JIAN_YING_MODE}, result_sha256=result_hash,
                **result_metadata,
            )
    except Exception as exc:
        failure = {
            "id": job_id,
            "kind": "jianying-matting-failure",
            "media_id": media_id,
            "mode": JIAN_YING_MODE,
            "error_type": type(exc).__name__,
            "message": str(exc)[:2000],
            "progress": progress_state["percent"],
            "processed_frames": progress_state["frames"],
            "failed_at": time.time(),
        }
        try:
            job_dir.mkdir(parents=True, exist_ok=True)
            temporary = job_dir / "failure.json.tmp"
            temporary.write_text(json.dumps(failure, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary.replace(job_dir / "failure.json")
        except OSError:
            pass
        with lock:
            jobs.setdefault(job_id, {"id": job_id, "kind": "matting"})
            jobs[job_id].update(
                status="error",
                progress=progress_state["percent"],
                code=(str(exc).split(":", 1)[0] if str(exc).startswith("JIAN_YING_") else type(exc).__name__),
                message=str(exc),
            )


def load_matting_jobs() -> None:
    """Restore only completed Jianying MOV jobs; old custom jobs stay inert."""
    try:
        directories = list(JOBS_DIR.iterdir())
    except OSError:
        return
    for job_dir in directories:
        job_id = job_dir.name
        if not job_dir.is_dir() or job_dir.is_symlink() or not re.fullmatch(r"[0-9a-f]{32}", job_id):
            continue
        try:
            timing = json.loads((job_dir / "timing.json").read_text(encoding="utf-8"))
            metadata = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
            if (
                not isinstance(timing, dict)
                or not isinstance(metadata, dict)
                or metadata.get("kind") != "matting"
                or timing.get("mode") != JIAN_YING_MODE
            ):
                continue
            result = _job_result_path(job_id, metadata)
            if result is None or not _has_alpha_channel(result, FFPROBE):
                continue
            result_hash = sha256(result)
            if metadata.get("result_sha256") not in (None, result_hash):
                continue
            gate = alpha_quality_gate(timing)
            jobs[job_id] = {
                "id": job_id,
                "kind": "matting",
                "status": "done",
                "progress": 100,
                "message": "已恢复剪映精细抠像结果",
                "timings": timing,
                "quality_gate": gate,
                "media_id": metadata.get("media_id"),
                "media_sha256": metadata.get("media_sha256"),
                "source_name": metadata.get("source_name", "剪映抠像结果"),
                "source_timings": metadata.get("source_timings") or timing,
                "options": {"mode": JIAN_YING_MODE},
                "result_sha256": result_hash,
                **_matte_result_metadata(
                    result,
                    result_format=metadata.get("result_format"),
                    result_video_codec=metadata.get("result_video_codec"),
                ),
            }
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            continue


def validate_matting_options(raw, duration=None) -> dict:
    """Accept no editable cutout options: Jianying fine mode is the sole path."""
    if raw is None:
        return {"mode": JIAN_YING_MODE}
    if not isinstance(raw, dict) or set(raw) != {"mode"} or raw.get("mode") != JIAN_YING_MODE:
        raise RequestError("JIAN_YING_MODE_REQUIRED")
    return {"mode": JIAN_YING_MODE}


def handoff_source_entry_digest(entry: dict) -> str:
    digest = entry.get("source_entry_sha256") if isinstance(entry, dict) else None
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("HANDOFF_SOURCE_ENTRY_DIGEST_MISSING")
    return digest


def export_reviewed_person(review: dict, job: dict) -> dict:
    """Publish the automatic packet only after queue-side alpha-gate validation."""
    if handoff_store is None:
        raise ValueError("HANDOFF_STORE_UNAVAILABLE")
    handoff_id = review.get("handoff_id") if isinstance(review, dict) else None
    entry = handoff_store.entry_for(handoff_id)
    if not entry or handoff_source_entry_digest(entry) != review.get("source_entry_sha256"):
        raise ValueError("AUTOMATIC_HANDOFF_SOURCE_ENTRY_MISMATCH")
    packet = handoff_store.export_approved(entry=entry, job=job, review=review, ffmpeg=FFMPEG)
    return {
        "packet_path": packet["packet_path"],
        "approval_version_id": packet["approval_version_id"],
        "review": packet["video_fusion_review"],
    }


def create_matting_queue() -> MattingQueue:
    queue = MattingQueue(
        DATA / "matting-queue.json",
        matting_job,
        jobs,
        lock,
        run_export=export_reviewed_person,
    )
    queue.transient_ui_retries = 5
    queue.transient_ui_retry_delay_s = 10.0
    return queue


def _submit_automatic_matting(body: dict) -> dict:
    if body.get("automated_handoff") is not True:
        raise RequestError("AUTOMATIC_HANDOFF_REQUIRED")
    media_id = body.get("id")
    item = get_item(media_id)
    if item.get("type") != "video":
        raise RequestError("人像抠像只接收已核验的原始视频。")
    options = validate_matting_options(body.get("options"))
    engine = cutout_engine_status()
    if not engine.get("execution_ready"):
        raise RequestError("JIAN_YING_ENGINE_UNAVAILABLE: " + str(engine.get("reason") or ""))
    sync_handoff_media()
    handoff_id = item.get("handoff_id")
    if body.get("handoff_id") not in (None, handoff_id):
        raise RequestError("交接身份与素材不一致。")
    if not isinstance(handoff_id, str) or media_id not in handoff_active_media:
        raise RequestError("该素材不在当前已核验的 Factory 原片清单中。")
    if handoff_store is None or matting_queue is None:
        raise RequestError("剪映自动交接服务尚未启动。")
    entry = handoff_store.entry_for(handoff_id)
    source_sha256 = item.get("source_sha256") or item.get("sha256")
    if (
        not entry
        or entry.get("source_sha256") != source_sha256
        or entry.get("handoff_id") != handoff_id
    ):
        raise RequestError("Factory 原片身份或来源清单无法核验。")
    try:
        queue_entry, created = matting_queue.enqueue(
            media_id,
            options,
            handoff_id=handoff_id,
            source_sha256=source_sha256,
            source_entry_sha256=handoff_source_entry_digest(entry),
            manual_retry=bool(body.get("manual_retry") is True),
        )
    except (OSError, ValueError) as exc:
        raise RequestError(str(exc)) from exc
    # This is intentionally idempotent. Factory persists these exact binding
    # fields before it waits for the filesystem approval packet.
    return {
        "id": queue_entry["id"],
        "queue_entry_id": queue_entry["id"],
        "job_id": queue_entry["job_id"],
        "handoff_id": handoff_id,
        "automated_handoff": True,
        "created": created,
    }


def _resume_automatic_import(entry_id: str, body: dict) -> dict:
    """Resume one inspected restart-blocked Jianying import.

    This is deliberately separate from Factory's idempotent submission route:
    it cannot be reached by queue boot/recovery, and it requires the precise
    interrupted job id plus an explicit automatic-handoff attestation.
    """
    if body.get("automated_handoff") is not True:
        raise RequestError("AUTOMATIC_HANDOFF_REQUIRED")
    if matting_queue is None:
        raise RequestError("剪映自动交接服务尚未启动。")
    try:
        entry = matting_queue.resume_import(
            entry_id,
            body.get("job_id"),
            automated_handoff=True,
        )
    except (OSError, ValueError) as exc:
        raise RequestError(str(exc)) from exc
    return {
        "id": entry["id"],
        "queue_entry_id": entry["id"],
        "job_id": entry["job_id"],
        "handoff_id": entry["handoff_id"],
        "automated_handoff": True,
        "created": False,
        "entry": entry,
    }


def _repair_import_via_direct_open_draft_receipt_v3(entry_id: str, body: dict) -> dict:
    """Apply the direct-only repair to the exact interrupted job."""
    if body.get("automated_handoff") is not True:
        raise RequestError("AUTOMATIC_HANDOFF_REQUIRED")
    if body.get("import_strategy_revision") != DIRECT_OPEN_DRAFT_RECEIPT_V3_STRATEGY:
        raise RequestError("DIRECT_OPEN_DRAFT_RECEIPT_STRATEGY_REVISION_REQUIRED")
    job_id = body.get("job_id")
    if not isinstance(job_id, str) or not re.fullmatch(r"[0-9a-f]{32}", job_id):
        raise RequestError("DIRECT_OPEN_DRAFT_RECEIPT_JOB_REQUIRED")
    if set(body) != {"job_id", "automated_handoff", "import_strategy_revision"}:
        raise RequestError("DIRECT_OPEN_DRAFT_RECEIPT_INVALID_REQUEST")
    if matting_queue is None:
        raise RequestError("剪映自动交接服务尚未启动。")
    try:
        entry = matting_queue.retry_import_via_direct_open_draft_receipt_v3(
            entry_id,
            job_id,
            automated_handoff=True,
            strategy_revision=DIRECT_OPEN_DRAFT_RECEIPT_V3_STRATEGY,
        )
    except (OSError, ValueError) as exc:
        raise RequestError(str(exc)) from exc
    return {
        "id": entry["id"],
        "queue_entry_id": entry["id"],
        "job_id": entry["job_id"],
        "handoff_id": entry["handoff_id"],
        "automated_handoff": True,
        "created": False,
        "entry": entry,
    }


def _repair_import_via_direct_open_draft_receipt(entry_id: str, body: dict) -> dict:
    """Queue one inspected v2 direct-open evidence repair, never a generic retry."""
    if body.get("automated_handoff") is not True:
        raise RequestError("AUTOMATIC_HANDOFF_REQUIRED")
    if body.get("import_strategy_revision") != DIRECT_OPEN_DRAFT_RECEIPT_STRATEGY:
        raise RequestError("DIRECT_OPEN_DRAFT_RECEIPT_STRATEGY_REVISION_REQUIRED")
    if matting_queue is None:
        raise RequestError("剪映自动交接服务尚未启动。")
    try:
        entry = matting_queue.retry_import_via_direct_open_draft_receipt(
            entry_id,
            body.get("job_id"),
            automated_handoff=True,
            strategy_revision=DIRECT_OPEN_DRAFT_RECEIPT_STRATEGY,
        )
    except (OSError, ValueError) as exc:
        raise RequestError(str(exc)) from exc
    return {
        "id": entry["id"],
        "queue_entry_id": entry["id"],
        "job_id": entry["job_id"],
        "handoff_id": entry["handoff_id"],
        "automated_handoff": True,
        "created": False,
        "entry": entry,
    }


def _archive_automatic_duplicate_failures(handoff_id: str, body: dict) -> dict:
    """Archive inspected inert duplicates before a separate disk cleanup.

    The queue mutation records the exact terminal job IDs but never deletes a
    file.  That separation ensures an accidental request cannot remove an
    import used by the one surviving Jianying recovery route.
    """
    if body.get("automated_handoff") is not True or body.get("archive_duplicate_failures") is not True:
        raise RequestError("AUTOMATIC_DUPLICATE_ARCHIVE_ATTESTATION_REQUIRED")
    if matting_queue is None:
        raise RequestError("剪映自动交接服务尚未启动。")
    try:
        return matting_queue.archive_duplicate_failures(
            handoff_id,
            canonical_entry_id=body.get("canonical_entry_id"),
        )
    except (OSError, ValueError) as exc:
        raise RequestError(str(exc)) from exc


class Handler(BaseHTTPRequestHandler):
    server_version = "VideoFusionJianyingCutout/1.0"

    def log_message(self, _format, *_args):
        pass

    def send_json(self, payload, status=200):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _same_origin(self):
        origin = self.headers.get("Origin")
        expected = f"http://127.0.0.1:{self.server.server_port}"
        if origin and origin != expected:
            raise RequestError("无效的请求来源。")

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise RequestError("请求长度无效。") from exc
        if not 0 < length <= MAX_JSON:
            raise RequestError("请求内容过大或为空。")
        try:
            payload = json.loads(self.rfile.read(length))
        except (ValueError, UnicodeDecodeError) as exc:
            raise RequestError("请求 JSON 无效。") from exc
        if not isinstance(payload, dict):
            raise RequestError("请求 JSON 必须是对象。")
        return payload

    @staticmethod
    def _display_name(row: dict) -> str | None:
        values = [
            str(row.get("market") or row.get("country") or "").strip(),
            str(row.get("product") or row.get("product_name") or row.get("keyword") or "").strip(),
            ("视频 " + str(row.get("video_id"))) if row.get("video_id") else "",
        ]
        values = [value for value in values if value]
        return " · ".join(values) or None

    def do_POST(self):
        try:
            self._same_origin()
            path = urllib.parse.urlsplit(self.path).path
            body = self._read_json()
            if path == "/api/matting":
                self.send_json(_submit_automatic_matting(body), 202)
                return
            resume = re.fullmatch(r"/api/matting-queue/([0-9a-f]{32})/resume-import", path)
            if resume:
                self.send_json(_resume_automatic_import(resume.group(1), body), 202)
                return
            direct_open_receipt_v3 = re.fullmatch(
                r"/api/matting-queue/([0-9a-f]{32})/retry-direct-open-draft-receipt-v3", path,
            )
            if direct_open_receipt_v3:
                self.send_json(
                    _repair_import_via_direct_open_draft_receipt_v3(direct_open_receipt_v3.group(1), body),
                    202,
                )
                return
            direct_open_receipt = re.fullmatch(
                r"/api/matting-queue/([0-9a-f]{32})/retry-direct-open-draft-receipt", path,
            )
            if direct_open_receipt:
                self.send_json(
                    _repair_import_via_direct_open_draft_receipt(direct_open_receipt.group(1), body), 202,
                )
                return
            archive = re.fullmatch(r"/api/matting-queue/([0-9a-f]{64})/archive-duplicates", path)
            if archive:
                self.send_json(_archive_automatic_duplicate_failures(archive.group(1), body), 202)
                return
            retry = re.fullmatch(r"/api/matting-queue/([0-9a-f]{32})/retry-export", path)
            if retry:
                if matting_queue is None:
                    raise RequestError("剪映自动交接服务尚未启动。")
                try:
                    entry = matting_queue.retry_export(retry.group(1), body.get("job_id"))
                except (OSError, ValueError) as exc:
                    raise RequestError(str(exc)) from exc
                self.send_json({"entry": entry, "handoff_status": entry["review"]["handoff_status"]}, 202)
                return
            self.send_json({"error": "此工作台仅提供剪映精细抠像和自动交接。"}, 404)
        except RequestError as exc:
            self.send_json({"error": str(exc)}, 400)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            self.send_json({"error": "服务处理请求失败。"}, 500)

    def do_GET(self):
        try:
            url = urllib.parse.urlsplit(self.path)
            path = url.path
            if path == "/":
                path = "/cutout.html"
            if path == "/api/health":
                self.send_json(health_payload())
                return
            if path == "/api/handoff":
                imported = sync_handoff_media()
                with lock:
                    active = [dict(item) for item in media.values() if item.get("id") in handoff_active_media]
                self.send_json({"imported": imported, "media": active})
                return
            if path == "/api/matting-queue":
                if matting_queue is None:
                    self.send_json({"error": "剪映抠像队列尚未启动。"}, 503)
                    return
                rows = matting_queue.get()
                with lock:
                    for row in rows:
                        name = self._display_name(media.get(row.get("media_id"), {}))
                        if name:
                            row["display_name"] = name
                self.send_json({"entries": rows})
                return
            if path in {"/cutout.html", "/cutout.js", "/cutout.css"}:
                if WEB is None:
                    raise RequestError("静态工作台尚未初始化。")
                target = (WEB / path.lstrip("/")).resolve()
                if target.parent != WEB or not target.is_file():
                    self.send_json({"error": "文件不存在。"}, 404)
                    return
                self._send_file(target, mimetypes.guess_type(target.name)[0] or "application/octet-stream")
                return
            self.send_json({"error": "此工作台仅提供剪映精细抠像。"}, 404)
        except RequestError as exc:
            self.send_json({"error": str(exc)}, 400)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            self.send_json({"error": "服务读取失败。"}, 500)

    def _send_file(self, path: Path, content_type: str):
        size = path.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        with path.open("rb") as stream:
            shutil.copyfileobj(stream, self.wfile)


def parse_args(argv=None):
    """Parse the launcher contract without exposing a second operating mode."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--web-dir", default=os.environ.get(
        "VIDEOSTUDIO_WEB_DIR", str(Path(__file__).resolve().parent.parent / "web"),
    ))
    # Factory's managed launcher sends this historical flag.  It is accepted
    # solely for launcher compatibility: this server is always cutout-only.
    parser.add_argument("--cutout-only", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--parent-pipe", action="store_true")
    return parser.parse_args(argv)


def main() -> None:
    global WEB, matting_queue, handoff_store
    args = parse_args()
    WEB = Path(args.web_dir).resolve()
    DATA.mkdir(parents=True, exist_ok=True)
    MEDIA.mkdir(exist_ok=True)
    JOBS_DIR.mkdir(exist_ok=True)
    load_media_index()
    load_matting_jobs()
    handoff_store = HandoffStore(default_inbox_path(), CANONICAL_APPROVED_ROOT)
    matting_queue = create_matting_queue()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    matting_queue.start()
    handoff_stop = threading.Event()
    threading.Thread(target=watch_handoff_media, args=(handoff_stop,), daemon=True).start()
    if args.parent_pipe:
        def stop_with_parent():
            sys.stdin.buffer.read()
            server.shutdown()
        threading.Thread(target=stop_with_parent, name="factory-parent-pipe", daemon=True).start()
    print(f"VideoFusion Jianying cutout ready on http://127.0.0.1:{server.server_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        handoff_stop.set()
        if matting_queue is not None:
            matting_queue.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
