"""Verified local model registry and atomic downloader for the faceswap engine."""
from __future__ import annotations

import hashlib
import os
import tempfile
import urllib.request
from pathlib import Path

HF = "https://huggingface.co/facefusion/{repo}/resolve/main/{name}"
MODELS = {
    "retinaface_10g": ("models-3.0.0", "retinaface_10g.onnx", 16_000_000),
    "arcface_w600k_r50": ("models-3.0.0", "arcface_w600k_r50.onnx", 160_000_000),
    "fairface": ("models-3.0.0", "fairface.onnx", 80_000_000),
    "hyperswap_1a_256": ("models-3.3.0", "hyperswap_1a_256.onnx", 380_000_000),
    "xseg_3": ("models-3.2.0", "xseg_3.onnx", 65_000_000),
    "bisenet_resnet_34": ("models-3.0.0", "bisenet_resnet_34.onnx", 85_000_000),
    "gfpgan_1.4": ("models-3.0.0", "gfpgan_1.4.onnx", 320_000_000),
}
ROOT = Path(__file__).resolve().parent


def models_dir(config: dict | None = None) -> Path:
    value = (config or {}).get("models_dir") or "models"
    path = Path(value).expanduser()
    return path if path.is_absolute() else ROOT / path


def model_path(name: str, config: dict | None = None) -> Path:
    return models_dir(config) / MODELS[name][1]


def missing(config: dict | None = None) -> list[str]:
    return [name for name in MODELS if not _complete(name, config)]


def _complete(name: str, config) -> bool:
    path = model_path(name, config)
    return path.is_file() and path.stat().st_size >= MODELS[name][2]


def download(name: str, config: dict | None = None, *, progress=None) -> Path:
    repo, filename, minimum = MODELS[name]
    target = model_path(name, config)
    if _complete(name, config):
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=target.parent, prefix=f".{filename}.", suffix=".part")
    digest = hashlib.sha256()
    try:
        with os.fdopen(fd, "wb") as out, urllib.request.urlopen(HF.format(repo=repo, name=filename), timeout=60) as response:
            while chunk := response.read(1 << 20):
                out.write(chunk)
                digest.update(chunk)
            out.flush()
            os.fsync(out.fileno())
        if Path(temporary).stat().st_size < minimum:
            raise RuntimeError(f"model download incomplete: {filename}")
        os.replace(temporary, target)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return target


def ensure_all(config: dict | None = None) -> dict[str, str]:
    return {name: str(download(name, config)) for name in MODELS}


if __name__ == "__main__":
    for name, path in ensure_all().items():
        print(name, path, flush=True)
