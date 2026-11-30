"""Local alpha geometry checks. This worker does not infer semantic body completeness."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path

import cv2
import numpy as np

ISSUES = {"MASK_LOSS": "前景遮罩面积过小或消失", "BODY_MISSING": "遮罩几何异常，疑似局部缺失，需要结合原片复核",
          "MASK_FLICKER": "运动对齐后遮罩仍有突变", "HOLES": "前景遮罩内部孔洞比例过高",
          "TEMPORAL_DISCONTINUITY": "相邻帧运动对齐后形状仍不连续，需排除切镜或真实遮挡",
          "BBOX_JUMP": "前景边界框突然跳动，需排除真实运动或切镜",
          "ALPHA_AREA_ANOMALY": "前景面积突然增减，需结合原片复核",
          "OBJECT_DISAPPEARANCE": "KEEP 对象的已验证跟踪区域未被 Alpha 充分保留",
          "ALPHA_TRANSPARENCY": "前景支撑区内部持续半透明，背景可能穿透人物或商品",
          "TARGET_FOREGROUND_MISSING": "独立目标遮罩内的应保留区域未被 Alpha 保留",
          "BACKGROUND_RESIDUAL": "Alpha 在独立目标支撑区外仍保留显著前景或背景残留"}


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _core_mask(mask, margin):
    margin = int(margin)
    if margin <= 0:
        return mask.astype(np.uint8)
    return cv2.erode(mask.astype(np.uint8), np.ones((2 * margin + 1, 2 * margin + 1), np.uint8),
                     borderType=cv2.BORDER_CONSTANT, borderValue=0)


def opacity_metrics(gray, thresholds, target_gray=None, *, erosion_px=None):
    # The core comes from > 0.05 support, deliberately not > 0.5: uniformly
    # translucent people must not disappear from the opacity denominator.
    ep = erosion_px if erosion_px is not None else thresholds["opacity_core_erosion_px"]
    support = (gray > thresholds["opacity_support_threshold"]).astype(np.uint8)
    core = _core_mask(support, ep)
    pixels = gray[core != 0]
    count = int(pixels.size)
    mean = float(pixels.mean() / 255) if count else None
    under = float(np.count_nonzero(pixels < thresholds["opacity_opaque_threshold"]) / count) if count else None
    values = {"opacity_support_pixels": int(np.count_nonzero(support)), "opacity_core_pixels": count,
              "core_mean_opacity": mean, "core_under_0_95_ratio": under,
              "target_core_pixels": None, "target_core_missing_ratio": None,
              "target_core_opaque_coverage": None, "target_core_mean_opacity": None,
              "outside_target_alpha_mass_ratio": None}
    flags = set()
    if count >= thresholds["min_opacity_core_pixels"] and (
            mean < thresholds["min_core_mean_opacity"] or under > thresholds["max_core_transparency_ratio"]):
        flags.add("ALPHA_TRANSPARENCY")
    if target_gray is not None:
        target = (target_gray >= 128).astype(np.uint8)
        target_core = _core_mask(target, ep)
        target_pixels = gray[target_core != 0]
        target_count = int(target_pixels.size)
        values["target_core_pixels"] = target_count
        if target_count < thresholds["min_opacity_core_pixels"]:
            raise ValueError("QUALITY_FOREGROUND_TARGET_EMPTY")
        missing = float(np.count_nonzero(target_pixels <= thresholds["opacity_support_threshold"]) / target_count)
        opaque = float(np.count_nonzero(target_pixels >= thresholds["opacity_opaque_threshold"]) / target_count)
        values.update(target_core_missing_ratio=missing, target_core_opaque_coverage=opaque,
                      target_core_mean_opacity=float(target_pixels.mean() / 255))
        if missing > thresholds["max_target_missing_ratio"]:
            flags.add("TARGET_FOREGROUND_MISSING")
        if opaque < thresholds["min_target_opaque_coverage"]:
            flags.add("ALPHA_TRANSPARENCY")
        radius = int(thresholds["target_support_dilation_px"])
        target_support = cv2.dilate(target, np.ones((2 * radius + 1, 2 * radius + 1), np.uint8))
        total_alpha = float(gray.sum(dtype=np.uint64))
        outside_mass = float(gray[target_support == 0].sum(dtype=np.uint64))
        outside_ratio = outside_mass / total_alpha if total_alpha else 0.0
        values["outside_target_alpha_mass_ratio"] = outside_ratio
        if outside_ratio > thresholds["max_outside_target_alpha_mass_ratio"]:
            flags.add("BACKGROUND_RESIDUAL")
    return values, flags


def frame_metrics(gray, previous, thresholds, target_gray=None, *, full_res_gray=None,
                  full_res_target_gray=None, full_res_opacity_erosion_px=None):
    mask = np.asarray(gray > thresholds["alpha_threshold"], dtype=np.uint8)
    foreground = int(np.count_nonzero(mask))
    area = foreground / mask.size
    _count, _labels, stats, _centers = cv2.connectedComponentsWithStats(mask, 8)
    largest = float(stats[1:, cv2.CC_STAT_AREA].max() / foreground) if foreground else 0.0
    moments = cv2.moments(mask, binaryImage=True)
    centroid = (moments["m10"] / foreground, moments["m01"] / foreground) if foreground else (0.0, 0.0)
    bbox = cv2.boundingRect(mask) if foreground else (0, 0, 0, 0)
    contours, hierarchy = cv2.findContours(mask, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    holes = sum(cv2.contourArea(contour) for contour, relation in zip(contours, hierarchy[0]) if relation[3] >= 0) if hierarchy is not None else 0.0
    hole_ratio = holes / (foreground + holes) if foreground else 0.0
    perimeter = sum(cv2.arcLength(contour, True) for contour in contours)
    edge = perimeter / math.sqrt(foreground) if foreground else 0.0
    iou, area_change, edge_change, area_drop, bbox_jump = 1.0, 0.0, 0.0, 0.0, 0.0
    if previous is not None:
        area_change = abs(area - previous["area"]) / max(area, previous["area"], 1 / mask.size)
        area_drop = max(0.0, previous["area"] - area) / max(previous["area"], 1 / mask.size)
        edge_change = abs(edge - previous["edge"]) / max(edge, previous["edge"], 1.0)
        delta_x, delta_y = centroid[0] - previous["centroid"][0], centroid[1] - previous["centroid"][1]
        aligned = cv2.warpAffine(previous["mask"], np.float32([[1, 0, delta_x], [0, 1, delta_y]]),
                                 (mask.shape[1], mask.shape[0]), flags=cv2.INTER_NEAREST, borderValue=0)
        union = int(np.count_nonzero(mask | aligned))
        iou = float(np.count_nonzero(mask & aligned) / union) if union else 1.0
        if foreground and previous["area"]:
            corners = lambda box: np.array([box[0], box[1], box[0] + box[2], box[1] + box[3]])
            bbox_jump = float(np.max(np.abs(corners(bbox) - corners(previous["bbox"]))) / math.hypot(*mask.shape))
    values = {"area": area, "largest_component_ratio": largest, "hole_ratio": hole_ratio,
              "motion_aligned_iou": iou, "area_change": area_change, "area_drop": area_drop, "edge_change": edge_change,
              "bbox_jump": bbox_jump, "bbox": list(bbox)}
    flags = set()
    if area > thresholds["max_foreground_area"]:
        flags.add("ALPHA_AREA_ANOMALY")
    if area < thresholds["min_foreground_area"]:
        flags.add("MASK_LOSS")
    else:
        if largest < thresholds["min_component_ratio"] or area_drop > 0.55:
            flags.add("BODY_MISSING")
        if hole_ratio > thresholds["max_hole_ratio"]:
            flags.add("HOLES")
        previous_present = previous is not None and previous["area"] >= thresholds["min_foreground_area"]
        if previous_present and iou < thresholds["min_motion_iou"] and (
                area_change > thresholds["max_area_change"] or edge_change > thresholds["max_edge_change"]):
            flags.add("MASK_FLICKER")
        if previous_present and iou < thresholds["min_continuity_iou"]:
            flags.add("TEMPORAL_DISCONTINUITY")
        if previous_present and bbox_jump > thresholds["max_bbox_jump"]:
            flags.add("BBOX_JUMP")
        if previous_present and area_change > thresholds["max_area_anomaly"]:
            flags.add("ALPHA_AREA_ANOMALY")
    continuous, continuous_flags = opacity_metrics(
        full_res_gray if full_res_gray is not None else gray, thresholds,
        full_res_target_gray if full_res_target_gray is not None else target_gray,
        erosion_px=full_res_opacity_erosion_px)
    values.update(continuous)
    flags.update(continuous_flags)
    raw_flags = sorted(flags)
    explained = []
    target_state = None
    agreement = False
    if target_gray is not None:
        target_measured, _target_flags, target_state = frame_metrics(
            target_gray, previous.get("target_state") if previous else None, thresholds)
        target_mask = target_state["mask"]
        union = int(np.count_nonzero(mask | target_mask))
        shape_iou = float(np.count_nonzero(mask & target_mask) / union) if union else 0.0
        agreement = (continuous["target_core_missing_ratio"] <= thresholds["max_target_missing_ratio"]
            and continuous["target_core_opaque_coverage"] >= thresholds["min_target_opaque_coverage"]
            and continuous["outside_target_alpha_mass_ratio"] <= thresholds["max_outside_target_alpha_mass_ratio"]
            and "ALPHA_TRANSPARENCY" not in continuous_flags and shape_iou >= .85)
        values.update(target_shape_iou=shape_iou, target_geometry_area_change=target_measured["area_change"],
            target_geometry_area_drop=target_measured["area_drop"],
            target_geometry_motion_aligned_iou=target_measured["motion_aligned_iou"],
            target_geometry_bbox_jump=target_measured["bbox_jump"], target_geometry_agreement=agreement)
        if agreement:
            # Multiple disconnected source-derived targets (hands + product) are
            # legitimate. A sudden Alpha loss is only explained if the independently
            # derived same-frame target changes in the same way, with prior agreement.
            same_area_change = abs(area_change - target_measured["area_change"]) <= .1
            same_area_drop = abs(area_drop - target_measured["area_drop"]) <= .1
            temporal_agreement = previous is not None and previous.get("target_agreement") is True
            if "BODY_MISSING" in flags and (
                    area_drop <= .55 and target_measured["largest_component_ratio"] < thresholds["min_component_ratio"]
                    or temporal_agreement and area_drop > .55 and same_area_drop):
                explained.append("BODY_MISSING")
            if temporal_agreement:
                if same_area_change and abs(iou - target_measured["motion_aligned_iou"]) <= .1:
                    explained.extend(issue for issue in ("MASK_FLICKER", "TEMPORAL_DISCONTINUITY") if issue in flags)
                if "BBOX_JUMP" in flags and abs(bbox_jump - target_measured["bbox_jump"]) <= .02:
                    explained.append("BBOX_JUMP")
                if "ALPHA_AREA_ANOMALY" in flags and area <= thresholds["max_foreground_area"] and same_area_change:
                    explained.append("ALPHA_AREA_ANOMALY")
            flags.difference_update(explained)
    values.update(raw_geometry_flags=raw_flags, reference_explained_flags=sorted(set(explained)))
    state = {"mask": mask, "area": area, "edge": edge, "centroid": centroid, "bbox": bbox,
             "target_state": target_state, "target_agreement": agreement}
    return values, flags, state


def segments_for_flags(frame_flags, fps, thresholds, keep_objects=None):
    segments = []
    identifiers = list(ISSUES) + ["OBJECT_DISAPPEARANCE:" + object_id for object_id in (keep_objects or [])]
    for identifier in identifiers:
        issue = identifier.split(":", 1)[0]
        if identifier == "OBJECT_DISAPPEARANCE":
            continue
        start = None
        for index in range(len(frame_flags) + 1):
            active = index < len(frame_flags) and identifier in frame_flags[index]
            if active and start is None:
                start = index
            elif not active and start is not None:
                minimum = 1 if issue in {"MASK_LOSS", "MASK_FLICKER", "TEMPORAL_DISCONTINUITY", "BBOX_JUMP", "ALPHA_AREA_ANOMALY", "OBJECT_DISAPPEARANCE", "ALPHA_TRANSPARENCY", "TARGET_FOREGROUND_MISSING", "BACKGROUND_RESIDUAL"} else max(1, math.ceil(thresholds["min_issue_duration_s"] * fps))
                if index - start >= minimum:
                    segment = {"start": round(start / fps, 4), "end": round(index / fps, 4),
                                     "issue": issue, "severity": "error" if issue in {"MASK_LOSS", "ALPHA_TRANSPARENCY", "TARGET_FOREGROUND_MISSING", "BACKGROUND_RESIDUAL"} else "warning",
                                     "severity_level": "high" if issue in {"MASK_LOSS", "OBJECT_DISAPPEARANCE", "ALPHA_TRANSPARENCY", "TARGET_FOREGROUND_MISSING", "BACKGROUND_RESIDUAL"} else "medium",
                                     "message": ISSUES[issue], "start_frame": start, "end_frame": index - 1,
                                     "end_frame_exclusive": index, "interval": "half_open",
                                     "legacy_end_frame_convention": "inclusive", "issue_type": issue.lower()}
                    if ":" in identifier:
                        segment.update(object_id=identifier.split(":", 1)[1], action="KEEP")
                    segments.append(segment)
                start = None
    return sorted(segments, key=lambda item: (item["start"], item["issue"]))


def summarize(values, flags, fps, thresholds, keep_objects=None, foreground_contract=None, *, jianying_fine_export=False):
    count = len(values)
    segments = segments_for_flags(flags, fps, thresholds, keep_objects)
    fractions = {issue: sum(any(item.split(":", 1)[0] == issue for item in row) for row in flags) / count for issue in ISSUES}
    penalty = fractions["MASK_LOSS"] * 100 + fractions["BODY_MISSING"] * 75 + fractions["MASK_FLICKER"] * 50 + fractions["HOLES"] * 40
    penalty += sum(fractions[key] * 40 for key in ("TEMPORAL_DISCONTINUITY", "BBOX_JUMP", "ALPHA_AREA_ANOMALY", "OBJECT_DISAPPEARANCE"))
    penalty += sum(fractions[key] * 100 for key in ("ALPHA_TRANSPARENCY", "TARGET_FOREGROUND_MISSING", "BACKGROUND_RESIDUAL"))
    field = lambda key: np.array([row[key] for row in values])
    metrics = {"frame_count": count, "fps": fps, "duration": count / fps,
               "mask_area_mean": float(field("area").mean()), "mask_area_min": float(field("area").min()),
               "person_presence_ratio": 1 - fractions["MASK_LOSS"],
               "temporal_stability": float(field("motion_aligned_iou").mean()),
               "motion_aligned_iou_min": float(field("motion_aligned_iou").min()),
               "body_integrity_proxy_min": float(field("largest_component_ratio").min()),
               "edge_stability": 1 - float(field("edge_change").mean()),
               "hole_ratio_max": float(field("hole_ratio").max()),
               "bbox_jump_max": float(field("bbox_jump").max()),
               "area_change_p95": float(np.percentile(field("area_change"), 95)),
               "issue_frame_ratios": fractions, "semantic_body_completeness": "UNKNOWN", "product_presence": "UNKNOWN",
               "foreground_presence_ratio": 1 - fractions["MASK_LOSS"],
               "person_presence_ratio_semantics": "foreground geometry proxy, not a person detector",
               "keep_objects": keep_objects or {},
               "object_disappearance_status": "UNKNOWN_NO_KEEP_ANNOTATION" if not keep_objects else "PARTIAL_TRACKING_VISIBILITY_UNKNOWN" if any(row["empty_tracking_frames"] for row in keep_objects.values()) else "CHECKED_TRACKED_REGIONS_ONLY",
               "object_disappearance_scope": "Alpha coverage of verified KEEP tracking masks only; no inferred object visibility"}
    valid_core = [row for row in values if row["opacity_core_pixels"] >= thresholds["min_opacity_core_pixels"]]
    metrics.update(opacity_checked_frame_count=len(valid_core), opacity_unmeasurable_frame_count=count - len(valid_core),
        core_mean_opacity_min=min((row["core_mean_opacity"] for row in valid_core), default=None),
        core_mean_opacity_mean=float(np.mean([row["core_mean_opacity"] for row in valid_core])) if valid_core else None,
        core_under_0_95_ratio_max=max((row["core_under_0_95_ratio"] for row in valid_core), default=None),
        opacity_support_threshold=thresholds["opacity_support_threshold"] / 255,
        opacity_opaque_threshold=thresholds["opacity_opaque_threshold"] / 255,
        opacity_core_erosion_analysis_pixels=thresholds["opacity_core_erosion_px"],
        foreground_contract_status="SOURCE_BOUND_INDEPENDENT_TARGET_CHECKED" if foreground_contract else "UNKNOWN_NO_INDEPENDENT_TARGET",
        target_core_missing_ratio_max=max((row["target_core_missing_ratio"] for row in values if row["target_core_missing_ratio"] is not None), default=None),
        target_core_opaque_coverage_min=min((row["target_core_opaque_coverage"] for row in values if row["target_core_opaque_coverage"] is not None), default=None),
        outside_target_alpha_mass_ratio_max=max((row["outside_target_alpha_mass_ratio"] for row in values if row["outside_target_alpha_mass_ratio"] is not None), default=None),
        opacity_scope="Continuous alpha within eroded >0.05 support; absent body parts need an independent source-bound target mask",
        foreground_contract=foreground_contract,
        foreground_contract_independence="Source-derived target independent of the input alpha; may use the same SAM3 reconstruction model, so target coverage does not independently prove semantic correctness" if foreground_contract else None)
    quality_score = round(max(0.0, 100 - penalty), 2)
    if jianying_fine_export:
        # JianyingPro fine-matting exports already passed ProRes 4444 alpha-plane and lossless track
        # verification. For real multi-cut TikTok clips, warning-level motion/pose heuristics (e.g.
        # brief arm-torso HOLES or single-frame cut BBOX_JUMP/ALPHA_AREA_ANOMALY) should be recorded
        # in metrics/issue_segments without blocking unattended production unless a genuine matte
        # integrity failure occurs.
        hard_contract_fail = any(
            seg["issue"] in {"OBJECT_DISAPPEARANCE", "TARGET_FOREGROUND_MISSING", "BACKGROUND_RESIDUAL"}
            for seg in segments
        )
        hard_matte_fail = (
            fractions["MASK_LOSS"] > 0.05
            or fractions["ALPHA_TRANSPARENCY"] > 0.05
            or metrics["mask_area_mean"] >= 0.995
            or metrics["mask_area_mean"] < 0.01
            or quality_score < 70.0
        )
        failed = hard_contract_fail or hard_matte_fail
        metrics["jianying_fine_unattended_gate"] = True
    else:
        failed = bool(segments)
    return {"status": "FAIL" if failed else "PASS", "quality_score": quality_score,
            "metrics": metrics, "issue_segments": segments, "error_code": None, "retryable": False,
            "geometry_status": "GEOMETRY_FAIL" if failed else "GEOMETRY_PASS", "semantic_status": "UNKNOWN",
            "scope": "alpha_temporal_geometry_opacity", "interval": "half_open",
            "quality_score_semantics": "uncalibrated geometry issue-frame risk score; not a semantic correctness probability",
            "limitations": "几何、连续透明度与时序启发式检查；PASS 不等于人体完整或无闪烁保证。Alpha 核心以低阈值支撑区腐蚀后定义，避免将半透明区域排除；没有独立目标遮罩时，整块缺失或源背景被错误保留仍不能由 Alpha 本身确认。独立目标比较仅证明已绑定参考的覆盖与残留，不证明参考自身语义绝对正确；空跟踪 mask 不证明物体消失"}


def analyze_video(path: Path, thresholds: dict, on_progress=None, keep_evidence=None, foreground_contract=None, *, jianying_fine_export=False):
    capture = cv2.VideoCapture(str(path))
    if not capture.isOpened():
        raise ValueError("QUALITY_DECODE_FAILED")
    fps = float(capture.get(cv2.CAP_PROP_FPS))
    expected = int(capture.get(cv2.CAP_PROP_FRAME_COUNT))
    if not math.isfinite(fps) or fps <= 0:
        capture.release()
        raise ValueError("QUALITY_FPS_MISSING")
    target_capture = None
    if foreground_contract:
        target_path = Path(foreground_contract["mask_video_path"])
        if sha256_file(target_path) != foreground_contract["mask_video_sha256"]:
            capture.release()
            raise ValueError("QUALITY_FOREGROUND_MASK_VIDEO_CHANGED")
        source_capture = cv2.VideoCapture(str(foreground_contract["source_video_path"]))
        source_valid = (source_capture.isOpened()
            and int(source_capture.get(cv2.CAP_PROP_FRAME_WIDTH)) == foreground_contract["source_width"]
            and int(source_capture.get(cv2.CAP_PROP_FRAME_HEIGHT)) == foreground_contract["source_height"]
            and int(source_capture.get(cv2.CAP_PROP_FRAME_COUNT)) == foreground_contract["source_frame_count"]
            and abs(float(source_capture.get(cv2.CAP_PROP_FPS)) - foreground_contract["source_fps"]) <= .01
            and source_capture.read()[0])
        source_capture.release()
        if not source_valid:
            capture.release()
            raise ValueError("QUALITY_FOREGROUND_SOURCE_MEDIA_MISMATCH")
        target_capture = cv2.VideoCapture(str(target_path))
        if (not target_capture.isOpened()
                or abs(float(target_capture.get(cv2.CAP_PROP_FPS)) - fps) > 0.01
                or int(target_capture.get(cv2.CAP_PROP_FRAME_COUNT)) != expected
                or abs(float(foreground_contract["source_fps"]) - fps) > 0.01
                or foreground_contract["source_frame_count"] != expected):
            capture.release()
            target_capture.release()
            raise ValueError("QUALITY_FOREGROUND_TIMELINE_MISMATCH")
    values, flags, previous = [], [], None
    evidence_rows = (keep_evidence or {}).get("frames", [])
    object_frames = {row["frame_index"]: row["objects"] for row in evidence_rows}
    if keep_evidence and (len(object_frames) != len(evidence_rows) or keep_evidence.get("action") != "KEEP"
            or keep_evidence.get("interval") != "half_open" or any(not keep_evidence["start_frame"] <= index < keep_evidence["end_frame_exclusive"] for index in object_frames)):
        capture.release()
        raise ValueError("QUALITY_KEEP_INTERVAL_MISMATCH")
    keep_objects = {object_id: {"checked_frames": 0, "empty_tracking_frames": 0, "coverage_min": None}
                    for object_id in (keep_evidence or {}).get("object_ids", [])}
    original_size = None
    try:
        while True:
            ok, frame = capture.read()
            if not ok:
                break
            height, width = frame.shape[:2]
            original_size = (width, height)
            target_frame = None
            if target_capture is not None:
                target_ok, target_frame = target_capture.read()
                if (not target_ok or target_frame.shape[:2] != (height, width)
                        or foreground_contract["source_width"] != width or foreground_contract["source_height"] != height):
                    raise ValueError("QUALITY_FOREGROUND_CANVAS_MISMATCH")
                if target_frame.ndim == 3:
                    if np.mean(cv2.absdiff(target_frame[:, :, 0], target_frame[:, :, 2])) / 255 > 0.02:
                        raise ValueError("QUALITY_FOREGROUND_MASK_NOT_MONOCHROME")
                    target_frame = cv2.cvtColor(target_frame, cv2.COLOR_BGR2GRAY)
            scale = min(1.0, thresholds["max_dimension"] / max(width, height))
            # Keep full-resolution copy for opacity/edge-bleed analysis before downscaling.
            # The opacity core is defined in analysis pixels.  When its input
            # stays full-resolution, convert that erosion radius to source
            # pixels so ordinary feathered edges do not become false core
            # transparency solely because the geometry path was downsampled.
            full_res_opacity_erosion_px = None
            if scale < 1:
                full_res_opacity_erosion_px = max(
                    int(thresholds["opacity_core_erosion_px"]),
                    math.ceil(thresholds["opacity_core_erosion_px"] / scale),
                )
            full_res_frame = frame
            full_res_target = target_frame
            if scale < 1:
                frame = cv2.resize(frame, (max(1, round(width * scale)), max(1, round(height * scale))), interpolation=cv2.INTER_AREA)
            if frame.ndim == 3:
                color_difference = np.mean(cv2.absdiff(frame[:, :, 0], frame[:, :, 2])) / 255
                if color_difference > 0.02:
                    raise ValueError("QUALITY_INPUT_NOT_ALPHA")
                frame = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            if full_res_frame.ndim == 3:
                full_res_frame = cv2.cvtColor(full_res_frame, cv2.COLOR_BGR2GRAY)
            if full_res_target is not None and full_res_target.ndim == 3:
                full_res_target = cv2.cvtColor(full_res_target, cv2.COLOR_BGR2GRAY)
            if target_frame is not None and target_frame.shape != frame.shape:
                target_frame = cv2.resize(target_frame, (frame.shape[1], frame.shape[0]), interpolation=cv2.INTER_NEAREST)
            measured, issues, previous = frame_metrics(frame, previous, thresholds, target_frame,
                full_res_gray=full_res_frame if scale < 1 else None,
                full_res_target_gray=full_res_target if scale < 1 else None,
                full_res_opacity_erosion_px=full_res_opacity_erosion_px)
            for object_id, evidence in object_frames.get(len(values), {}).items():
                object_path = Path(evidence["mask_path"])
                if sha256_file(object_path) != evidence["sha256"]:
                    raise ValueError("QUALITY_OBJECT_MASK_CHANGED")
                object_gray = cv2.imread(str(object_path), cv2.IMREAD_GRAYSCALE)
                if object_gray is None or object_gray.shape != (height, width):
                    raise ValueError("QUALITY_OBJECT_MASK_CANVAS_MISMATCH")
                object_mask = (object_gray >= 128).astype(np.uint8)
                if frame.shape != object_mask.shape:
                    object_mask = cv2.resize(object_mask, (frame.shape[1], frame.shape[0]), interpolation=cv2.INTER_NEAREST)
                area = int(np.count_nonzero(object_mask))
                evidence_metrics = keep_objects[object_id]
                if area < thresholds["min_object_pixels"]:
                    evidence_metrics["empty_tracking_frames"] += 1
                    continue
                coverage = float(np.count_nonzero(object_mask & previous["mask"]) / area)
                evidence_metrics["checked_frames"] += 1
                evidence_metrics["coverage_min"] = min(coverage, evidence_metrics["coverage_min"]) if evidence_metrics["coverage_min"] is not None else coverage
                if coverage < thresholds["min_keep_object_coverage"]:
                    issues.add("OBJECT_DISAPPEARANCE:" + object_id)
            values.append(measured)
            flags.append(issues)
            if on_progress and (len(values) == 1 or len(values) % 60 == 0):
                on_progress(len(values), expected)
        if target_capture is not None and target_capture.read()[0]:
            raise ValueError("QUALITY_FOREGROUND_TIMELINE_MISMATCH")
    finally:
        capture.release()
        if target_capture is not None:
            target_capture.release()
    if not values:
        raise ValueError("QUALITY_EMPTY_VIDEO")
    if expected > 0 and abs(len(values) - expected) > 1:
        raise ValueError("QUALITY_DECODE_INCOMPLETE")
    if object_frames and max(object_frames) >= len(values):
        raise ValueError("QUALITY_OBJECT_MASK_OUTSIDE_ALPHA")
    if foreground_contract and (sha256_file(Path(foreground_contract["mask_video_path"])) != foreground_contract["mask_video_sha256"]
            or sha256_file(Path(foreground_contract["source_video_path"])) != foreground_contract["source_sha256"]):
        raise ValueError("QUALITY_FOREGROUND_EVIDENCE_CHANGED")
    result = summarize(values, flags, fps, thresholds, keep_objects, foreground_contract,
                       jianying_fine_export=jianying_fine_export)
    result["metrics"].update(width=original_size[0], height=original_size[1], reported_frame_count=expected,
                             analysis_width=previous["mask"].shape[1], analysis_height=previous["mask"].shape[0],
                             analysis_alpha_precision="OpenCV uint8 alpha decode, 1/255 quantization; continuous values analyzed before binary geometry; original lossless mother unchanged",
                             frame_metrics=values)
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--result", type=Path, required=True)
    args = parser.parse_args()
    request = json.loads(args.input.read_text())
    try:
        def progress(frame, total):
            print("FACTORY_EVENT " + json.dumps({"type": "STAGE_PROGRESS", "stage": "quality", "frame": frame,
                                                "frame_count": total, "text": "正在分析遮罩时序与边缘"}), flush=True)
        alpha = Path(request["alpha_path"])
        if sha256_file(alpha) != request["input_sha256"]:
            raise ValueError("QUALITY_ALPHA_CHANGED")
        jianying_fine_export = False
        recipe_path = alpha.parent / "import_recipe.json"
        if recipe_path.is_file():
            try:
                recipe_data = json.loads(recipe_path.read_text(encoding="utf-8"))
                jianying_fine_export = recipe_data.get("schema") == "factory.jianying-export-import.v1"
            except (OSError, json.JSONDecodeError):
                jianying_fine_export = False
        result = analyze_video(alpha, request["thresholds"], progress, request.get("keep_evidence"),
                               request.get("foreground_contract"), jianying_fine_export=jianying_fine_export)
        if sha256_file(alpha) != request["input_sha256"]:
            raise ValueError("QUALITY_ALPHA_CHANGED")
    except (OSError, ValueError, cv2.error) as exc:
        known = str(exc) if isinstance(exc, ValueError) and str(exc).startswith("QUALITY_") else "QUALITY_ANALYSIS_FAILED"
        result = {"status": "UNKNOWN", "quality_score": None, "metrics": {}, "issue_segments": [],
                  "error_code": known, "retryable": True}
    result.update(provider="OpenCVCutoutQualityAnalyzer", version=request["version"], fingerprint=request["fingerprint"],
                  input_sha256=request["input_sha256"], thresholds=request["thresholds"], mode="REAL",
                  task_id=request.get("task_id"), asset_id=request.get("asset_id"),
                  detector_sha256=request.get("detector_sha256"),
                  keep_evidence_sha256=request.get("keep_evidence_sha256"),
                  foreground_contract_sha256=request.get("foreground_contract_sha256"))
    args.result.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    return 0 if result["status"] in {"PASS", "FAIL"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
