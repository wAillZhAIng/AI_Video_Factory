"""Generate diverse frontal target faces or verify manually uploaded library portraits."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import cv2
import numpy as np

from core import Attributes, Detector, Embedder, age_group

PROFILES = {
    "US": ("American", ["美国"], "light skin, European-American features"),
    "UK": ("British", ["英国"], "fair skin, British features"),
    "DE": ("German", ["德国"], "fair skin, German Central-European features, light brown or blond hair"),
    "FR": ("French", ["法国"], "fair skin, French Western-European features"),
    "ES": ("Spanish", ["西班牙"], "light olive skin, Spanish Southern-European features, dark brown hair"),
    "MX": ("Mexican", ["墨西哥"], "medium tan skin, Mexican Latin-American features, dark hair"),
    "BR": ("Brazilian", ["巴西"], "light brown skin, Brazilian features"),
    "JP": ("Japanese", ["日本"], "East Asian Japanese features, fair skin, black hair"),
    "KR": ("Korean", ["韩国"], "East Asian Korean features, fair skin, black hair"),
    "VN": ("Vietnamese", ["越南"], "Southeast Asian Vietnamese features, light tan skin, black hair"),
    "TH": ("Thai", ["泰国"], "Southeast Asian Thai features, tan skin, black hair"),
    "ID": ("Indonesian", ["印尼", "印度尼西亚"], "Southeast Asian Indonesian features, tan skin, dark hair"),
    "MY": ("Malaysian", ["马来西亚"], "Southeast Asian Malaysian features, tan skin, dark hair"),
    "PH": ("Filipino", ["菲律宾"], "Southeast Asian Filipino features, tan skin, dark hair"),
    "SG": ("Singaporean", ["新加坡"], "East and Southeast Asian Singaporean features"),
    "AU": ("Australian", ["澳大利亚", "澳洲"], "fair to light tan skin, European-Australian features"),
    "CA": ("Canadian", ["加拿大"], "fair skin, European-Canadian features"),
    "IT": ("Italian", ["意大利"], "olive skin, Italian Southern-European features, dark hair"),
    "SA": ("Saudi Arabian", ["沙特"], "Arab features, olive tan skin, dark hair"),
    "AE": ("Emirati", ["阿联酋"], "Arab features, olive tan skin, dark hair"),
    "TR": ("Turkish", ["土耳其"], "Turkish features, olive skin, dark hair"),
    "PL": ("Polish", ["波兰"], "fair skin, Polish Eastern-European features"),
}
AGE_TEXT = {"20s": "in her/his 20s", "30s": "in her/his 30s", "40s+": "in her/his 40s"}
APPEARANCE_VARIANTS = (
    "oval face shape, arched dark eyebrows, deep almond eyes, defined cheekbones",
    "round soft jawline, thick straight eyebrows, bright wide-set eyes, warm freckles",
    "heart-shaped face, sculpted brow bone, high nose bridge, expressive full lips",
    "diamond face shape, subtle dimples, clean natural complexion, warm hazel eyes",
    "square soft chin, prominent cheekbones, relaxed natural expression, matte skin",
    "long slender face, thin feathered eyebrows, dark expressive eyes, gentle smile",
    "athletic facial structure, rich warm skin undertone, natural defined jawline",
    "youthful round cheeks, thick dark lashes, straight nose, clear radiant skin",
)


def nationality(country: str) -> str:
    text = (country or "").strip()
    upper = text.upper()
    for code, (name, aliases, _) in PROFILES.items():
        if upper == code or upper == name.upper() or text in aliases:
            return name
    return ""


def descriptor(country: str) -> str:
    name = nationality(country)
    return next((d for _, (n, _, d) in PROFILES.items() if n == name), "") if name else ""


def build_prompt(country: str, gender: str, group: str, *, variant_idx: int = 0, style_prompt: str = "") -> str:
    who = "woman" if gender == "female" else "man"
    origin = nationality(country)
    age = AGE_TEXT.get(group, AGE_TEXT["20s"]).replace("her/his", "her" if gender == "female" else "his")
    look = descriptor(country)
    variant = APPEARANCE_VARIANTS[abs(int(variant_idx)) % len(APPEARANCE_VARIANTS)]
    extra = f", {style_prompt.strip()}" if style_prompt and style_prompt.strip() else ""
    return (f"Studio portrait photo of an adult {origin + ' ' if origin else ''}{who} {age}"
            f"{' (' + look + ')' if look else ''}, {variant}{extra}, frontal view looking "
            "straight at the camera, face fully visible, neutral soft diffuse lighting, natural skin texture, "
            "slight friendly smile, no glasses, no bangs covering the eyes, hair away from the face, plain light background")


def generate_image(config: dict, prompt: str, seed: int, output: Path) -> None:
    command = [str(Path(sys.executable).parent / config["mflux_command"]), "--model", config["mflux_model"],
               "--prompt", prompt, "--width", str(config["mflux_size"]), "--height", str(config["mflux_size"]),
               "--steps", str(config["mflux_steps"]), "--seed", str(seed), "--output", str(output)]
    result = subprocess.run(command, capture_output=True, text=True)  # child exit frees all Metal memory
    if result.returncode or not output.is_file():
        raise RuntimeError("FACESWAP_FACE_GENERATION_FAILED: " + (result.stderr or result.stdout)[-600:])


_DEFAULT_GENERATE_IMAGE = generate_image


class _MfluxWorker:
    """One warm child process reused across retries; exits on close so Metal memory is fully freed."""

    def __init__(self, config: dict):
        self.config = config
        self.proc = subprocess.Popen(
            [sys.executable, "-B", str(Path(__file__).resolve()), "--mflux-worker", "--model", str(config["mflux_model"])],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1,
        )
        ready = self._read()
        if not ready.get("ready"):
            self.close()
            raise RuntimeError("FACESWAP_MFLUX_WORKER_NOT_READY")

    def _read(self) -> dict:
        line = self.proc.stdout.readline() if self.proc.stdout else ""
        if not line:
            raise RuntimeError("FACESWAP_MFLUX_WORKER_EXITED")
        return json.loads(line)

    def generate(self, prompt: str, seed: int, output: Path) -> None:
        request = {"prompt": prompt, "seed": int(seed), "width": int(self.config["mflux_size"]),
                   "height": int(self.config["mflux_size"]), "steps": int(self.config["mflux_steps"]), "output": str(output)}
        try:
            self.proc.stdin.write(json.dumps(request) + "\n")
            self.proc.stdin.flush()
            reply = self._read()
        except (OSError, ValueError) as exc:
            raise RuntimeError("FACESWAP_MFLUX_WORKER_IO_FAILED: " + str(exc)) from exc
        if not reply.get("ok") or not output.is_file():
            raise RuntimeError("FACESWAP_FACE_GENERATION_FAILED: " + str(reply.get("error", ""))[-600:])

    def close(self) -> None:
        proc = self.proc
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        if proc.stdout:
            proc.stdout.close()


def _worker_main(model_name: str) -> int:
    proto_fd = os.dup(1)
    os.dup2(2, 1)  # stray library stdout must never corrupt the JSON-lines protocol
    proto = os.fdopen(proto_fd, "w", buffering=1)
    from mflux.models.common.config.model_config import ModelConfig
    from mflux.models.z_image.variants.z_image import ZImage

    model = ZImage(model_config=ModelConfig.from_name(model_name, base_model=None))
    proto.write(json.dumps({"ready": True}) + "\n")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            image = model.generate_image(seed=int(req["seed"]), prompt=req["prompt"], width=int(req["width"]),
                                         height=int(req["height"]), num_inference_steps=int(req["steps"]))
            image.save(path=req["output"])
            proto.write(json.dumps({"ok": True}) + "\n")
        except Exception as exc:  # noqa: BLE001 - report to parent, keep serving
            proto.write(json.dumps({"ok": False, "error": str(exc)[-600:]}) + "\n")
    return 0


def verify(image: np.ndarray, gender: str | None, detector: Detector, attributes: Attributes,
           *, max_yaw: float = 12.0, min_sharpness: float = 40.0):
    faces = detector(image)
    if len(faces) != 1:
        return False, f"faces={len(faces)}", None
    face = faces[0]
    if face.yaw > max_yaw:
        return False, f"yaw={face.yaw:.1f}", None
    x1, y1, x2, y2 = (int(max(0, v)) for v in face.bbox)
    crop = image[y1:y2, x1:x2]
    if crop.size == 0 or cv2.Laplacian(cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY), cv2.CV_64F).var() < min_sharpness:
        return False, "blurry", None
    detected_gender, detected_bucket = attributes(image, face.kps)
    if gender and detected_gender != gender:
        return False, "gender_mismatch", None
    return True, "ok", {"face": face, "gender": detected_gender, "age_bucket": detected_bucket,
                        "age_group": age_group(detected_bucket)}


def verify_uploaded(image: np.ndarray, detector: Detector, attributes: Attributes, embedder: Embedder,
                    *, gender_override: str | None = None, age_group_override: str | None = None) -> dict:
    if image is None or image.size == 0:
        raise ValueError("FACE_LIBRARY_IMAGE_UNREADABLE")
    ok, reason, info = verify(image, None, detector, attributes, max_yaw=20.0, min_sharpness=25.0)
    if not ok or info is None:
        raise ValueError(f"FACE_LIBRARY_GATE_FAILED:{reason}")
    face = info["face"]
    embedding = embedder(image, face.kps).astype(np.float32)
    return {
        "embedding": embedding,
        "gender": gender_override if gender_override in {"female", "male"} else info["gender"],
        "age_bucket": info["age_bucket"],
        "age_group": age_group_override if age_group_override in {"20s", "30s", "40s+"} else info["age_group"],
        "yaw": round(float(face.yaw), 2),
    }


def passes_similarity(embedding: np.ndarray, *, host_embedding: np.ndarray | None = None,
                      exclude_embeddings: list[np.ndarray] | None = None,
                      max_host_similarity: float = 0.35, dedup_similarity: float = 0.55) -> tuple[bool, float]:
    max_seen = -1.0
    if host_embedding is not None:
        sim = float(np.dot(embedding, host_embedding))
        max_seen = max(max_seen, sim)
        if sim > max_host_similarity:
            return False, sim
    for other in (exclude_embeddings or ()):
        sim = float(np.dot(embedding, other))
        max_seen = max(max_seen, sim)
        if sim > dedup_similarity:
            return False, sim
    return True, max_seen


def synthesize(config: dict, country: str, gender: str, bucket_group: str, seed: int, workdir: Path,
               detector: Detector, embedder: Embedder, attributes: Attributes,
               *, host_embedding: np.ndarray | None = None, exclude_embeddings: list[np.ndarray] | None = None,
               style_prompt: str = "") -> dict:
    last = "not_run"
    max_host = float(config.get("max_host_similarity", 0.35))
    dedup_sim = float(config.get("library_dedup_similarity", 0.55))
    retries = max(1, int(config["face_retries"]))
    fallback = None
    relaxed_fallback = None
    relax_accept_from = max(4, retries // 2) if retries >= 6 else max(1, retries - 1)
    workdir.mkdir(parents=True, exist_ok=True)
    worker = None
    use_warm_worker = generate_image is _DEFAULT_GENERATE_IMAGE and bool(config.get("mflux_model"))
    try:
        for attempt in range(retries):
            candidate_seed = int(seed) + (attempt * 17 if attempt < 6 else attempt * 1009)
            prompt = build_prompt(country, gender, bucket_group, variant_idx=candidate_seed + attempt, style_prompt=style_prompt)
            path = workdir / f"target_face_{candidate_seed}.png"
            if use_warm_worker and worker is None:
                try:
                    worker = _MfluxWorker(config)
                except (OSError, RuntimeError, ValueError):
                    use_warm_worker = False
            if worker is not None:
                try:
                    worker.generate(prompt, candidate_seed, path)
                except RuntimeError:
                    worker.close()
                    worker, use_warm_worker = None, False
                    generate_image(config, prompt, candidate_seed, path)
            else:
                generate_image(config, prompt, candidate_seed, path)
            image = cv2.imread(str(path))
            if image is None or image.size == 0:
                last = "unreadable"
                continue
            ok, last, info = verify(image, gender, detector, attributes)
            relaxed = False
            if not ok or info is None:
                r_ok, _, r_info = verify(image, gender, detector, attributes, max_yaw=20.0, min_sharpness=20.0)
                if not r_ok or r_info is None:
                    continue
                info = r_info
                relaxed = True
            embedding = embedder(image, info["face"].kps).astype(np.float32)
            diverse, score = passes_similarity(
                embedding, host_embedding=host_embedding, exclude_embeddings=exclude_embeddings,
                max_host_similarity=max_host, dedup_similarity=dedup_sim,
            )
            candidate = {"path": str(path), "seed": candidate_seed, "prompt": prompt, "attempts": attempt + 1,
                         "embedding": embedding, "max_similarity": round(float(score), 4)}
            if not relaxed:
                if diverse:
                    return candidate
                last = f"too_similar:{score:.3f}"
                if fallback is None or score < fallback["max_similarity"]:
                    fallback = candidate
            else:
                if diverse and attempt >= relax_accept_from:
                    return candidate
                if relaxed_fallback is None or score < relaxed_fallback["max_similarity"]:
                    relaxed_fallback = candidate
    finally:
        if worker is not None:
            worker.close()
    if fallback is not None:
        return fallback
    if relaxed_fallback is not None:
        return relaxed_fallback
    raise RuntimeError("FACESWAP_FACE_GATE_FAILED:" + last)


if __name__ == "__main__":
    if "--mflux-worker" in sys.argv:
        sys.exit(_worker_main(sys.argv[sys.argv.index("--model") + 1]))
