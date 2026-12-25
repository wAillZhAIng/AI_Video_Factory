"""Pass 1: lock the primary speaker and vote gender/age, sampling the video sparsely."""
from __future__ import annotations

import cv2
import numpy as np

from core import Attributes, Detector, Embedder, age_group


def _sharpness(bgr: np.ndarray, bbox: np.ndarray) -> float:
    x1, y1, x2, y2 = (int(max(0, v)) for v in bbox)
    crop = bgr[y1:y2, x1:x2]
    if crop.size == 0:
        return 0.0
    return float(cv2.Laplacian(cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY), cv2.CV_64F).var())


def cluster_faces(observations: list[dict], threshold: float) -> list[dict]:
    clusters: list[dict] = []
    for obs in observations:
        best, best_sim = None, threshold
        for cluster in clusters:
            sim = float(np.dot(cluster["centroid"], obs["embedding"]))
            if sim >= best_sim:
                best, best_sim = cluster, sim
        if best is None:
            best = {"members": [], "centroid": obs["embedding"].copy()}
            clusters.append(best)
        best["members"].append(obs)
        mean = np.mean([m["embedding"] for m in best["members"]], axis=0)
        best["centroid"] = mean / (np.linalg.norm(mean) or 1.0)
    return clusters


def score_clusters(clusters: list[dict], sampled: int) -> list[dict]:
    """0.45 frame coverage + 0.35 mean face area (relative to frame) + 0.20 centre weight."""
    for cluster in clusters:
        frames = {m["frame"] for m in cluster["members"]}
        cluster["score"] = (0.45 * len(frames) / max(1, sampled)
                            + 0.35 * float(np.mean([m["area"] for m in cluster["members"]]))
                            + 0.20 * float(np.mean([m["center"] for m in cluster["members"]])))
    return sorted(clusters, key=lambda c: -c["score"])


def analyze(video: str, config: dict, detector: Detector, embedder: Embedder, attributes: Attributes) -> dict:
    capture = cv2.VideoCapture(video)
    fps = capture.get(cv2.CAP_PROP_FPS) or 30.0
    step = max(1, int(round(fps * float(config["sample_interval_s"]))))
    observations, sampled, index = [], 0, 0
    while True:
        if not capture.grab():
            break
        if index % step == 0:
            ok, frame = capture.retrieve()
            if ok:
                height, width = frame.shape[:2]
                detected = detector.multi(frame)
                top_score = max((f.score for f in detected), default=0.0)
                for face in detected:
                    center = 1.0 - min(1.0, abs((face.bbox[0] + face.bbox[2]) / 2 / width - .5) * 2)
                    keep_img = face.score > 0.42 or (face.score >= top_score and top_score > 0.0)
                    observations.append({
                        "frame": sampled, "embedding": embedder(frame, face.kps), "kps": face.kps, "yaw": face.yaw,
                        "area": face.area / float(width * height), "center": center, "score": face.score,
                        "sharp": _sharpness(frame, face.bbox), "image": frame.copy() if keep_img else None})
                sampled += 1
        index += 1
    capture.release()
    if not observations:
        raise RuntimeError("FACESWAP_NO_FACE_FOUND")
    clusters = score_clusters(cluster_faces(observations, float(config["cluster_similarity"])), sampled)
    primary = clusters[0]
    usable = [m for m in primary["members"] if m["image"] is not None and m["yaw"] < 30]
    usable = sorted(usable or [m for m in primary["members"] if m["image"] is not None] or primary["members"],
                    key=lambda m: -(m["sharp"] * m["area"] * m["score"]))[:10]
    reference = np.mean([m["embedding"] for m in usable], axis=0)
    reference /= np.linalg.norm(reference) or 1.0
    genders, ages = [], []
    for member in usable:
        if member["image"] is not None:
            gender, age = attributes(member["image"], member["kps"])
            genders.append(gender)
            ages.append(age)
    if not genders:
        gender, age = "female", "20-29"
    else:
        gender = max(set(genders), key=genders.count)
        age = max(set(ages), key=ages.count)
    multi = len(clusters) > 1 and clusters[1]["score"] > .75 * primary["score"]
    second = None
    if len(clusters) > 1 and config["multi_host_mode"] == "swap_top_two" and multi:
        pool = [m for m in clusters[1]["members"] if m["image"] is not None]
        if pool:
            best = max(pool, key=lambda m: m["sharp"] * m["area"] * m["score"])
            g2, a2 = attributes(best["image"], best["kps"])
            second = {"embedding": clusters[1]["centroid"], "gender": g2, "age_group": age_group(a2)}
    return {
        "reference_embedding": reference, "gender": gender, "age_bucket": age, "age_group": age_group(age),
        "multi_host_detected": bool(multi), "cluster_count": len(clusters), "sampled_frames": sampled,
        "primary_score": round(primary["score"], 4),
        "second": second,
    }
