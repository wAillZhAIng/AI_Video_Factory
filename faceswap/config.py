from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
DEFAULTS = {
    "enabled": True, "models_dir": "models", "temp_dir": "", "providers": "auto",
    "mflux_model": "filipstrand/Z-Image-Turbo-mflux-4bit", "mflux_command": "mflux-generate-z-image-turbo",
    "mflux_steps": 8, "mflux_size": 512, "swapper_model": "hyperswap_1a_256", "enhancer_enabled": False,
    "enhancer_blend": 0.55, "reference_similarity": 0.40, "cluster_similarity": 0.45,
    "multi_host_mode": "primary_only", "occlusion_full_visible": 0.50, "occlusion_skip_visible": 0.32,
    "yaw_fade_start_deg": 50.0, "yaw_fade_end_deg": 65.0, "mask_blur": 0.12, "sample_interval_s": 0.25,
    "face_retries": 6, "crf": 18, "swap_passes": 2,
    "frame_stride_60fps": 2, "color_match_strength": 0.65,
    "max_host_similarity": 0.35, "library_dedup_similarity": 0.55,
    "compute_lane": "gpu", "auto_face_pool_enabled": True,
    "fg30_cache_enabled": True, "fg30_cache_max_entries": 4,
}


def load_config(path: str | Path | None = None, overrides: dict | None = None) -> dict:
    config = dict(DEFAULTS)
    path = Path(path) if path else ROOT / "config.yaml"
    if path.is_file():
        config.update({k: v for k, v in (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).items() if k in DEFAULTS})
    config.update({k: v for k, v in (overrides or {}).items() if k in DEFAULTS and v is not None})
    if config["multi_host_mode"] not in {"primary_only", "swap_top_two"}:
        raise ValueError("invalid multi_host_mode")
    if config["compute_lane"] not in {"gpu", "ane"}:
        raise ValueError("invalid compute_lane")
    if not 0 <= float(config["enhancer_blend"]) <= 1:
        raise ValueError("invalid enhancer_blend")
    if not 0 <= float(config["color_match_strength"]) <= 1:
        raise ValueError("invalid color_match_strength")
    if int(config["frame_stride_60fps"]) not in {1, 2}:
        raise ValueError("invalid frame_stride_60fps")
    if not 0.1 <= float(config["max_host_similarity"]) <= 0.9:
        raise ValueError("invalid max_host_similarity")
    return config
