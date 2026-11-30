from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


DEFAULTS: dict[str, Any] = {
    "keyword_source": "local_xlsx",
    "excel_path": "keywords.xlsx",
    "tencent_docs_url": "",
    "tencent_docs_cache_path": "data/tencent_docs_keywords.xlsx",
    "tencent_docs_export_timeout_s": 60,
    "tencent_docs_max_export_bytes": 25 * 1024 * 1024,
    "profile_path": "chrome-profile",
    "chrome_executable": "",
    "keep_chrome_running": False,
    "cdp_endpoint": "http://127.0.0.1:9222",
    "search_timeout_ms": 60000,
    "page_wait_ms": 7000,
    "search_max_results": 0,
    "search_max_scrolls": 60,
    "search_scroll_wait_ms": 1800,
    "search_stable_rounds": 3,
    "request_timeout_s": 30,
    "download_retries": 2,
    "download_retry_backoff_s": 1.5,
    "download_min_file_bytes": 1024,
    # Keep probing downloaded media for a readable video, but allow the user
    # to disable the resolution gate when the source is an original VidBee
    # export whose dimensions should not be inferred from a platform stream.
    "download_require_resolution": True,
    "download_min_short_side": 1080,
    "download_min_long_side": 1920,
    "download_min_video_bitrate": 0,
    "download_strategy": "page_playback",
    "vidbee_automation_descriptor_path": "",
    "vidbee_automation_timeout_s": 15,
    "vidbee_quality_format": "bestvideo+bestaudio/best",
    "vidbee_container_format": "auto",
    "vidbee_max_attempts": 3,
    "vidbee_wait_for_completion": True,
    "vidbee_wait_timeout_s": 900,
    "vidbee_poll_interval_s": 5,
    "vidbee_require_watermark_review": True,
    "authorized_originals_enabled": False,
    "authorized_originals_manifest_path": "authorized_source_downloader/authorized_sources.csv",
    "authorized_originals_allowed_hosts": "",
    "min_views": 100_000,
    "min_like_view_ratio": 0.012,
    "sample_frames": 9,
    "min_sample_fps": 0.01,
    "product_preview_frames": 3,
    "product_preview_wait_ms": 1000,
    "product_preview_min_file_bytes": 1024,
    "product_match_min_confidence": 0.85,
    "product_match_api_enabled": False,
    "product_match_api_base_url": "",
    "product_match_api_model": "",
    "product_match_api_key_env": "TIKTOK_AUTO_PRODUCT_VISION_API_KEY",
    "product_match_api_timeout_s": 60,
    "semantic_api_enabled": False,
    "semantic_api_base_url": "",
    "semantic_api_model": "",
    "semantic_api_key_env": "TIKTOK_AUTO_SEMANTIC_VISION_API_KEY",
    "semantic_api_timeout_s": 120,
    "semantic_min_confidence": 0.85,
    "semantic_max_tokens": 2000,
    "semantic_frame_width": 384,
    "semantic_guidance": "",
    "reference_product_match_required": "pass",
    "accepted_product_match": "pass",
    "accepted_ai_origin": "likely_real",
    "accepted_cutout_suitability": "pass",
    # Kept enabled by default for existing installations. The project config
    # can disable it when the downstream ComfyUI workflow has been validated.
    "accepted_require_cutout_suitability": True,
    "manual_review_on_uncertain": True,
    "resume_on_config_change": True,
    "resume_retry_reasons": "processing_error,analysis_error,metrics_not_found,reference_image_read_error,product_reference_uncertain,download_quality_below_minimum,vidbee_download_pending,vidbee_handoff_unavailable,vidbee_status_unavailable",
    "cleanup_enabled": True,
    "cleanup_rejected_artifacts": True,
    "cleanup_partial_files": True,
    "cleanup_tencent_docs_export": True,
    "debug_retention_days": 7,
    "downloads_dir": "downloads",
    "output_dir": "output",
    "data_dir": "data",
    "log_dir": "logs",
}


def _scalar(value: str) -> Any:
    value = value.strip()
    if not value:
        return ""
    if value[0:1] in {"'", '"'} and value[-1:] == value[0]:
        return value[1:-1]
    lowered = value.casefold()
    if lowered in {"true", "yes", "on"}:
        return True
    if lowered in {"false", "no", "off"}:
        return False
    try:
        return float(value) if any(ch in value for ch in ".eE") else int(value)
    except ValueError:
        return value


def load_config(path: str | Path) -> dict[str, Any]:
    """Load the intentionally flat config.yaml without requiring PyYAML."""
    path = Path(path)
    config = dict(DEFAULTS)
    if not path.exists():
        return config
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        if key in config:
            config[key] = _scalar(value.split(" #", 1)[0])
    if path.name == "config.yaml":
        overrides = json.loads(os.environ.get("STUDIO_COLLECTOR_MODEL_OVERRIDES", "{}"))
        if not isinstance(overrides, dict):
            raise ValueError("invalid Studio collector model configuration")
        for prefix, managed_flag in (("product_match", "_studio_product_api"), ("semantic", "_studio_semantic_api")):
            for field in ("base_url", "model", "key_env"):
                key = f"{prefix}_api_{field}"
                if isinstance(overrides.get(key), str):
                    config[key] = overrides[key]
                    config[managed_flag] = True
    return config


def resolve_paths(root: Path, config: dict[str, Any]) -> dict[str, Any]:
    resolved = dict(config)
    for key in ("excel_path", "profile_path", "tencent_docs_cache_path", "authorized_originals_manifest_path", "downloads_dir", "output_dir", "data_dir", "log_dir"):
        resolved[key] = (root / str(config[key])).resolve()
    chrome_executable = str(config.get("chrome_executable", "")).strip()
    if chrome_executable:
        resolved["chrome_executable"] = (root / Path(chrome_executable).expanduser()).resolve()
    descriptor_path = str(config.get("vidbee_automation_descriptor_path", "")).strip()
    if descriptor_path:
        resolved["vidbee_automation_descriptor_path"] = Path(descriptor_path).expanduser().resolve()
    return resolved
