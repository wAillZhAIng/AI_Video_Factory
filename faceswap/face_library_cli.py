"""Face library CLI for manual portrait ingestion and local AI face generation."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import load_config  # noqa: E402
from core import Attributes, Detector, Embedder  # noqa: E402
from face_synthesizer import synthesize, verify_uploaded  # noqa: E402
from models import missing  # noqa: E402


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_face_entry(directory: Path, bgr_or_png_path: np.ndarray | Path, embedding: np.ndarray) -> dict:
    directory.mkdir(parents=True, exist_ok=True)
    face_path = directory / "face.png"
    if isinstance(bgr_or_png_path, Path):
        shutil.copyfile(bgr_or_png_path, face_path)
    else:
        if not cv2.imwrite(str(face_path), bgr_or_png_path):
            raise RuntimeError("FACE_LIBRARY_IMAGE_WRITE_FAILED")
    emb_path = directory / "embedding.npy"
    vec = np.asarray(embedding, dtype=np.float32).reshape(-1)
    vec = vec / (np.linalg.norm(vec) or 1.0)
    np.save(str(emb_path), vec)
    return {
        "face_path": str(face_path),
        "face_sha256": _sha256_file(face_path),
        "embedding_path": str(emb_path),
        "embedding_sha256": _sha256_file(emb_path),
    }


def cmd_ingest(args) -> dict:
    config = load_config()
    absent = missing(config)
    if absent:
        raise RuntimeError("FACESWAP_MODELS_MISSING:" + ",".join(absent))
    meta = json.loads(Path(args.meta).read_text(encoding="utf-8")) if args.meta else {}
    image = cv2.imread(str(args.image))
    detector, embedder, attributes = Detector(config), Embedder(config), Attributes(config)
    info = verify_uploaded(
        image, detector, attributes, embedder,
        gender_override=meta.get("gender"),
        age_group_override=meta.get("age_group"),
    )
    h, w = image.shape[:2]
    max_side = 1024
    if max(h, w) > max_side:
        scale = max_side / float(max(h, w))
        image = cv2.resize(image, (max(1, int(round(w * scale))), max(1, int(round(h * scale)))), interpolation=cv2.INTER_AREA)
    saved = _write_face_entry(Path(args.output_dir), image, info["embedding"])
    return {
        "status": "READY",
        "gender": info["gender"],
        "age_bucket": info["age_bucket"],
        "age_group": info["age_group"],
        "yaw": info["yaw"],
        **saved,
    }


def cmd_generate(args) -> dict:
    config = load_config()
    absent = missing(config)
    if absent:
        raise RuntimeError("FACESWAP_MODELS_MISSING:" + ",".join(absent))
    req = json.loads(Path(args.request).read_text(encoding="utf-8"))
    country = str(req.get("country") or "")
    gender = str(req.get("gender") or "female")
    age_group = str(req.get("age_group") or "20s")
    count = max(1, min(20, int(req.get("count", 1))))
    base_seed = int(req.get("seed", 101))
    style_prompt = str(req.get("style_prompt") or "")
    library_root = Path(req["library_root"]).resolve()
    exclude = []
    for item in req.get("existing_embedding_paths") or []:
        p = Path(item)
        if p.is_file():
            exclude.append(np.load(str(p)).astype(np.float32).reshape(-1))

    detector, embedder, attributes = Detector(config), Embedder(config), Attributes(config)
    work = Path(tempfile.mkdtemp(prefix="face-lib-gen-"))
    created = []
    try:
        for idx in range(count):
            face_id = "face-" + uuid.uuid4().hex[:16]
            entry_work = work / face_id
            entry_work.mkdir(parents=True, exist_ok=True)
            res = synthesize(
                config, country, gender, age_group,
                base_seed + idx * 131,
                entry_work, detector, embedder, attributes,
                exclude_embeddings=exclude, style_prompt=style_prompt,
            )
            saved = _write_face_entry(library_root / face_id, Path(res["path"]), res["embedding"])
            exclude.append(res["embedding"])
            created.append({
                "face_id": face_id,
                "country": country,
                "gender": gender,
                "age_group": age_group,
                "seed": res["seed"],
                "prompt": res["prompt"],
                "attempts": res["attempts"],
                **saved,
            })
        return {"status": "READY", "created": created}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("ingest", "generate"), required=True)
    parser.add_argument("--image", type=Path)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--meta", type=Path)
    parser.add_argument("--request", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.mode == "ingest":
            payload = cmd_ingest(args)
        else:
            payload = cmd_generate(args)
    except Exception as exc:
        payload = {
            "status": "FAILED",
            "error_code": str(exc).split(":", 1)[0] or type(exc).__name__,
            "message": str(exc)[:800],
        }
    args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if payload.get("status") == "READY" else 2


if __name__ == "__main__":
    sys.exit(main())
