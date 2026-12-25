"""ONNX building blocks: detection, embedding, attributes, swap, occlusion, region parsing, enhancement."""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import cv2
import numpy as np
import onnxruntime as ort

from models import model_path

TEMPLATES = {
    "arcface_112": np.array([[.34191607, .46157411], [.65653393, .45983393], [.500225, .64050536],
                             [.37097589, .82469196], [.63151696, .82325089]], dtype=np.float32),
    "arcface_128": np.array([[.36167656, .40387734], [.63696719, .40235469], [.50019687, .56044219],
                             [.38710391, .72160547], [.61507734, .72034453]], dtype=np.float32),
    "ffhq_512": np.array([[.37691676, .46864664], [.62285697, .46912813], [.50123859, .61331904],
                          [.39308822, .725411], [.61150205, .72490465]], dtype=np.float32),
}
AGE_BUCKETS = ["0-2", "3-9", "10-19", "20-29", "30-39", "40-49", "50-59", "60-69", "70+"]
FACE_REGIONS = (1, 2, 3, 4, 5, 10, 11, 12, 13)  # skin, brows, eyes, nose, mouth, lips


class Net:
    def __init__(self, name: str, config: dict, *, coreml_mlprogram: bool = False):
        path = str(model_path(name, config))
        wanted = ["CPUExecutionProvider"]
        provider_candidates = [wanted]
        if config.get("providers", "auto") == "auto" and "CoreMLExecutionProvider" in ort.get_available_providers():
            if coreml_mlprogram:
                # Dual-lane Apple Silicon scheduling: lane "gpu" runs on GPU while lane "ane" runs on M-series Neural Engine.
                lane = str(config.get("compute_lane") or "gpu").lower()
                if lane == "ane":
                    provider_candidates = [
                        [("CoreMLExecutionProvider", {"ModelFormat": "MLProgram", "MLComputeUnits": "CPUAndNeuralEngine"}),
                         "CPUExecutionProvider"],
                        [("CoreMLExecutionProvider", {"ModelFormat": "MLProgram", "MLComputeUnits": "CPUAndGPU"}),
                         "CPUExecutionProvider"],
                        ["CPUExecutionProvider"],
                    ]
                else:
                    provider_candidates = [
                        [("CoreMLExecutionProvider", {"ModelFormat": "MLProgram", "MLComputeUnits": "CPUAndGPU"}),
                         "CPUExecutionProvider"],
                        ["CPUExecutionProvider"],
                    ]
            else:
                provider_candidates = [["CoreMLExecutionProvider", "CPUExecutionProvider"], ["CPUExecutionProvider"]]
        options = ort.SessionOptions()
        options.log_severity_level = 3
        self.session = None
        chosen = ["CPUExecutionProvider"]
        for cand in provider_candidates:
            try:
                self.session = ort.InferenceSession(path, options, providers=cand)
                chosen = cand
                break
            except Exception:
                continue
        if self.session is None:
            self.session = ort.InferenceSession(path, options, providers=["CPUExecutionProvider"])
            chosen = ["CPUExecutionProvider"]
        self._cpu = chosen == ["CPUExecutionProvider"]
        self._path, self._options = path, options

    def __call__(self, feed: dict):
        try:
            return self.session.run(None, feed)
        except Exception:
            if self._cpu:
                raise
            self.session = ort.InferenceSession(self._path, self._options, providers=["CPUExecutionProvider"])
            self._cpu = True
            return self.session.run(None, feed)


@dataclass
class Face:
    bbox: np.ndarray
    kps: np.ndarray
    score: float
    embedding: np.ndarray | None = None
    yaw: float = 0.0
    extra: dict = field(default_factory=dict)

    @property
    def area(self) -> float:
        return float(max(0.0, self.bbox[2] - self.bbox[0]) * max(0.0, self.bbox[3] - self.bbox[1]))


def estimate_yaw(kps: np.ndarray) -> float:
    """Approximate absolute head yaw in degrees from five landmarks (eyes, nose, mouth corners)."""
    eye_l, eye_r, nose = kps[0], kps[1], kps[2]
    span = float(np.linalg.norm(eye_r - eye_l)) or 1.0
    offset = float(nose[0] - (eye_l[0] + eye_r[0]) / 2) / span
    return abs(math.degrees(math.asin(max(-1.0, min(1.0, offset / .62)))))


def fade_by_angle(yaw: float, start: float, end: float) -> float:
    if yaw <= start:
        return 1.0
    if yaw >= end:
        return 0.0
    return 1.0 - (yaw - start) / (end - start)


def fade_by_visibility(visible: float, full: float, skip: float) -> float:
    if visible >= full:
        return 1.0
    if visible <= skip:
        return 0.0
    return (visible - skip) / (full - skip)


def iou(a: np.ndarray, b: np.ndarray) -> float:
    x1, y1, x2, y2 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def warp_matrix(kps: np.ndarray, template: str, size: int) -> np.ndarray:
    matrix, _ = cv2.estimateAffinePartial2D(kps.astype(np.float32), TEMPLATES[template] * size,
                                            method=cv2.LMEDS)
    return matrix


def warp_face(frame: np.ndarray, kps: np.ndarray, template: str, size: int):
    matrix = warp_matrix(kps, template, size)
    return cv2.warpAffine(frame, matrix, (size, size), borderMode=cv2.BORDER_REPLICATE, flags=cv2.INTER_AREA), matrix


class Detector:
    SIZE = 640

    def __init__(self, config: dict):
        self.net = Net("retinaface_10g", config)

    def __call__(self, bgr: np.ndarray, threshold: float = .5) -> list[Face]:
        height, width = bgr.shape[:2]
        scale = min(self.SIZE / height, self.SIZE / width)
        resized = cv2.resize(bgr, (max(1, int(width * scale)), max(1, int(height * scale))))
        canvas = np.zeros((self.SIZE, self.SIZE, 3), np.uint8)
        canvas[:resized.shape[0], :resized.shape[1]] = resized
        blob = ((canvas[:, :, ::-1].astype(np.float32) - 127.5) / 128.0).transpose(2, 0, 1)[None]
        outputs = self.net({self.net.session.get_inputs()[0].name: blob})
        boxes, points, scores = [], [], []
        for index, stride in enumerate((8, 16, 32)):
            score, bbox, kps = outputs[index][:, 0], outputs[index + 3], outputs[index + 6]
            side = self.SIZE // stride
            grid = np.stack(np.mgrid[:side, :side][::-1], -1).reshape(-1, 2).astype(np.float32) * stride
            grid = np.repeat(grid, 2, axis=0)
            keep = score >= threshold
            if not keep.any():
                continue
            c, d, k = grid[keep], bbox[keep] * stride, kps[keep] * stride
            boxes.append(np.concatenate([c - d[:, :2], c + d[:, 2:]], 1))
            points.append((c[:, None, :] + k.reshape(-1, 5, 2)))
            scores.append(score[keep])
        if not boxes:
            return []
        boxes, points, scores = np.concatenate(boxes) / scale, np.concatenate(points) / scale, np.concatenate(scores)
        xywh = np.stack([boxes[:, 0], boxes[:, 1], boxes[:, 2] - boxes[:, 0], boxes[:, 3] - boxes[:, 1]], 1)
        picked = cv2.dnn.NMSBoxes(xywh.tolist(), scores.tolist(), threshold, .4)
        faces = []
        for i in np.array(picked).reshape(-1):
            faces.append(Face(boxes[i], points[i], float(scores[i])))
        for face in faces:
            face.yaw = estimate_yaw(face.kps)
        return sorted(faces, key=lambda f: -f.area)

    def multi(self, bgr: np.ndarray) -> list[Face]:
        faces = self(bgr)
        if faces:
            return faces
        for code, back in ((cv2.ROTATE_90_CLOCKWISE, cv2.ROTATE_90_COUNTERCLOCKWISE),
                           (cv2.ROTATE_90_COUNTERCLOCKWISE, cv2.ROTATE_90_CLOCKWISE)):
            rotated = cv2.rotate(bgr, code)
            found = self(rotated)
            if found:
                height, width = bgr.shape[:2]
                for f in found:  # map rotated coordinates back to the upright frame
                    pts = f.kps.copy()
                    if code == cv2.ROTATE_90_CLOCKWISE:
                        f.kps = np.stack([pts[:, 1], height - 1 - pts[:, 0]], 1)
                    else:
                        f.kps = np.stack([width - 1 - pts[:, 1], pts[:, 0]], 1)
                    xs, ys = f.kps[:, 0], f.kps[:, 1]
                    f.bbox = np.array([xs.min(), ys.min(), xs.max(), ys.max()], np.float32)
                return found
        return []


class Embedder:
    def __init__(self, config: dict):
        self.net = Net("arcface_w600k_r50", config)

    def __call__(self, bgr: np.ndarray, kps: np.ndarray) -> np.ndarray:
        crop, _ = warp_face(bgr, kps, "arcface_112", 112)
        blob = ((crop[:, :, ::-1].astype(np.float32) - 127.5) / 127.5).transpose(2, 0, 1)[None]
        vector = self.net({"input": blob})[0].reshape(-1)
        return vector / (np.linalg.norm(vector) or 1.0)


class Attributes:
    MEAN, STD = np.array([.485, .456, .406], np.float32), np.array([.229, .224, .225], np.float32)

    def __init__(self, config: dict):
        self.net = Net("fairface", config)

    def __call__(self, bgr: np.ndarray, kps: np.ndarray) -> tuple[str, str]:
        matrix = warp_matrix(kps, "arcface_112", 224)
        crop = cv2.warpAffine(bgr, matrix, (224, 224), borderMode=cv2.BORDER_REPLICATE)
        blob = (((crop[:, :, ::-1].astype(np.float32) / 255.0) - self.MEAN) / self.STD).transpose(2, 0, 1)[None]
        _, gender, age = self.net({"input": blob})
        return ("female" if int(gender[0]) == 1 else "male"), AGE_BUCKETS[int(age[0])]


def age_group(bucket: str) -> str:
    if bucket in {"0-2", "3-9", "10-19", "20-29"}:
        return "20s"
    return "30s" if bucket == "30-39" else "40s+"


class Swapper:
    def __init__(self, config: dict):
        self.net = Net(config["swapper_model"], config, coreml_mlprogram=True)
        self.passes = max(1, min(3, int(config.get("swap_passes", 2))))

    def __call__(self, bgr: np.ndarray, kps: np.ndarray, target_embedding: np.ndarray):
        crop, matrix = warp_face(bgr, kps, "arcface_128", 256)
        embedding = target_embedding.reshape(1, -1).astype(np.float32)
        current, first_mask = crop, None
        for _ in range(self.passes):  # a second pass measurably strengthens identity transfer on 256px swaps
            blob = ((current[:, :, ::-1].astype(np.float32) / 255.0 - .5) / .5).transpose(2, 0, 1)[None]
            output, mask = self.net({"source": embedding, "target": blob})
            current = (np.clip((output[0].transpose(1, 2, 0) + 1) / 2, 0, 1)[:, :, ::-1] * 255.0).astype(np.uint8)
            first_mask = np.clip(mask[0, 0], 0, 1) if first_mask is None else first_mask
        return crop, current, matrix, first_mask


class Occluder:
    def __init__(self, config: dict):
        self.net = Net("xseg_3", config)

    def __call__(self, crop256: np.ndarray) -> np.ndarray:
        blob = (cv2.resize(crop256, (256, 256)).astype(np.float32) / 255.0)[None]
        mask = np.clip(self.net({"input": blob})[0][0, :, :, 0], 0, 1)
        mask = cv2.GaussianBlur(mask, (0, 0), 5)
        return (np.clip(mask, .5, 1) - .5) * 2


class RegionParser:
    def __init__(self, config: dict):
        self.net = Net("bisenet_resnet_34", config)

    def __call__(self, crop256: np.ndarray) -> np.ndarray:
        crop = cv2.resize(crop256, (512, 512))
        blob = (crop[:, :, ::-1].astype(np.float32) / 127.5 - 1).transpose(2, 0, 1)[None]
        logits = self.net({"input": blob})[0][0]
        labels = logits.argmax(0)
        mask = np.isin(labels, FACE_REGIONS).astype(np.float32)
        return cv2.resize(mask, (256, 256), interpolation=cv2.INTER_LINEAR)


class Enhancer:
    def __init__(self, config: dict):
        self.net = Net("gfpgan_1.4", config)

    def __call__(self, bgr: np.ndarray, kps: np.ndarray):
        crop, matrix = warp_face(bgr, kps, "ffhq_512", 512)
        blob = ((crop[:, :, ::-1].astype(np.float32) / 255.0 - .5) / .5).transpose(2, 0, 1)[None]
        out = np.clip((self.net({"input": blob})[0][0].transpose(1, 2, 0) + 1) / 2, 0, 1)[:, :, ::-1] * 255.0
        return crop, out.astype(np.uint8), matrix


def box_mask(size: int, blur: float, padding: float = .03) -> np.ndarray:
    mask = np.ones((size, size), np.float32)
    pad = max(1, int(size * padding))
    mask[:pad] = mask[-pad:] = mask[:, :pad] = mask[:, -pad:] = 0
    kernel = max(3, int(size * min(0.18, max(0.04, blur))) | 1)
    return np.clip(cv2.GaussianBlur(mask, (kernel, kernel), 0), 0, 1)


def lab_match(source: np.ndarray, reference: np.ndarray, weight: np.ndarray, strength: float = 1.0) -> np.ndarray:
    """Move ``source`` colour statistics to ``reference`` using only weighted (visible skin) pixels."""
    strength = float(max(0.0, min(1.0, strength)))
    if strength <= 0.0:
        return source
    keep = weight > .5
    if keep.sum() < 64:
        return source
    s = cv2.cvtColor(source, cv2.COLOR_BGR2LAB).astype(np.float32)
    r = cv2.cvtColor(reference, cv2.COLOR_BGR2LAB).astype(np.float32)
    for ch in range(3):
        sm, ss = s[..., ch][keep].mean(), s[..., ch][keep].std() + 1e-3
        rm, rs = r[..., ch][keep].mean(), r[..., ch][keep].std() + 1e-3
        s[..., ch] = np.clip((s[..., ch] - sm) * min(1.6, max(.6, rs / ss)) + rm, 0, 255)
    matched = cv2.cvtColor(s.astype(np.uint8), cv2.COLOR_LAB2BGR)
    if strength >= 0.999:
        return matched
    return cv2.addWeighted(source, 1.0 - strength, matched, strength, 0)
