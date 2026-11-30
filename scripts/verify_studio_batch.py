#!/usr/bin/env python3
"""Inspect one Studio production batch and verify its archive without changing it."""

import argparse
import hashlib
import json
from datetime import datetime
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
ARCHIVE_SCHEMA = "factory.videofusion-completed.v1"
ORDINALS = set(range(1, 21))
RUNNING = {"CREATED", "COLLECTED", "QUEUED", "RUNNING"}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(path):
    sha256 = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            sha256.update(chunk)
    return sha256.hexdigest()


def owned_file(path, root):
    path = Path(path)
    require(not path.is_symlink() and path.is_file() and path.resolve().is_relative_to(root), f"Invalid file path: {path}")
    return path


def snapshot(runtime, video_id, task_id):
    with sqlite3.connect((runtime / "factory.sqlite").as_uri() + "?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        field, selector = ("id", task_id) if task_id else ("json_extract(context,'$.task_context.video_id')", video_id)
        tasks = db.execute(f"select * from tasks where {field}=?", (selector,)).fetchall()
        require(len(tasks) == 1, "Expected exactly one task; use --task-id if the video has multiple tasks")
        task = dict(tasks[0]); key = (task["id"],)
        assets = [dict(r) for r in db.execute("select * from video_assets where task_id=? and registry_status='registered'", key)]
        prompts = dict(db.execute("select id,ordinal from prompts where task_id=? and status='READY'", key))
        reviews = [dict(r) for r in db.execute("select id,asset_id,status from reviews where task_id=?", key)]
        approval_ids = {r[0] for r in db.execute("select entity_id from audit_logs where task_id=? and action='review.approve'", key)}
        runs = [dict(r) for r in db.execute("select id,stage,status,provider,error_code,progress,last_heartbeat "
                                          "from processing_runs where task_id=? order by id desc", key)]
        return task, assets, prompts, reviews, approval_ids, runs


def verify(runtime, args):
    task, assets, prompts, reviews, approval_ids, runs = snapshot(runtime, args.video_id, args.task_id)
    tid = task["id"]
    context = json.loads(task["context"])
    production = context.get("production", {})
    by_kind = {kind: {} for kind in ("background", "compose")}
    for asset in assets:
        asset["reference"] = json.loads(asset["legacy_reference"])
        if asset["type"] in by_kind and asset["status"] == "READY":
            ordinal = prompts.get(asset["reference"].get("prompt_id"))
            if ordinal in ORDINALS:
                by_kind[asset["type"]].setdefault(ordinal, []).append(asset)
    result = {"task": tid, "video_id": context["task_context"].get("video_id"), "task_status": task["status"],
              "stage": task["current_stage"], "ready_prompts": len(set(prompts.values()) & ORDINALS),
              "ready_backgrounds": len(by_kind["background"]), "ready_compositions": len(by_kind["compose"]),
              "latest_run": runs[0] if runs else None}
    if task["status"] != "COMPLETED":
        result.update(status="still_running" if task["status"] in RUNNING else "stopped",
                      waiting_reason=production.get("waiting", {}).get("reason"))
        return result

    policy = production["videofusion_policy"]
    checkpoint = production["first_composition"]
    receipts = runtime / "storage" / "completed_video_receipts"
    matching = []
    for path in receipts.glob("*.json"):
        receipt = json.loads(owned_file(path, receipts).read_text())
        if receipt.get("task_id") == tid and receipt.get("schema") == ARCHIVE_SCHEMA:
            matching.append((path, receipt))
    if not matching:
        return {**result, "status": "archive_pending"}
    require(len(matching) == 1 and task["current_stage"] == "final", "Expected one archive receipt for the completed task")
    receipt_path, receipt = matching[0]
    completion = [item for group in context.get("person_serial_queues", []) for item in group.get("completed", [])
                  if item.get("task_id") == tid and item.get("archive_schema") == ARCHIVE_SCHEMA]
    require(len(completion) == 1, "Expected one authoritative serial completion")
    completion = completion[0]
    archive_root = (runtime / "completed").resolve()
    receipt_identity = hashlib.sha256(json.dumps({"completion": completion, "destination": str(archive_root)},
                                                  sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    require(receipt["receipt_sha256"] == receipt_path.stem == receipt_identity
            and receipt["batch_id"] == completion["batch_id"] and receipt["completed_at"] == completion["completed_at"],
            "Archive receipt is not bound to this serial completion")
    completed_at = datetime.fromisoformat(receipt["completed_at"])
    require(completed_at.tzinfo is not None, "Archive completion timestamp is missing its time zone")
    expected_month = completed_at.astimezone().strftime("%Y-%m")
    month = Path(receipt["directory"])
    require(month == archive_root / expected_month and month.is_dir() and not month.is_symlink(), "Archive month/path mismatch")
    names = {item["filename"]: item["sha256"] for item in receipt["files"]}
    require(len(names) == len(receipt["files"]) == 20, "Archive receipt must contain 20 distinct videos")
    require({path.name for path in month.glob(f"{tid}__*")} == set(names), "Monthly archive is missing videos or has unexpected files for this task")
    require(all(row.is_file() and not row.is_symlink() and row.suffix == ".mp4" for row in month.iterdir()),
            "Monthly archive includes a non-MP4 entry")

    require(checkpoint["human_review"] == "NOT_REQUIRED" and checkpoint["composition_review_mode"] == "AUTOMATIC_POLICY",
            "Composition was not completed using the no-second-review policy")
    review_id = policy["person_review_id"]
    require(review_id in approval_ids and any(r["id"] == review_id and r["asset_id"] == policy["person_asset_id"]
                                              and r["status"] == "approved" for r in reviews), "Exact person approval not found")
    compose_ids = {a["id"] for a in assets if a["type"] == "compose"}
    require(not any(r["asset_id"] in compose_ids for r in reviews), "A second composition review exists")
    require(list(r["ordinal"] for r in completion["assets"]) == sorted(ORDINALS), "Serial completion is missing a BG ordinal")
    if checkpoint["geometry_status"] == "FAIL":
        quality_path = owned_file(checkpoint["quality_report_path"], runtime / "storage")
        quality = json.loads(quality_path.read_text())
        require(checkpoint["status"] == "VERIFIED" and checkpoint["person_quality_acceptance"] == "HUMAN_APPROVAL"
                and checkpoint["person_quality_review_id"] == review_id and quality["status"] == "FAIL"
                and quality["input_sha256"] == completion["alpha_sha256"]
                and quality["fingerprint"] == checkpoint["quality_fingerprint"]
                and digest(quality_path) == checkpoint["quality_report_sha256"], "Original geometry failure or approval evidence changed")
    else:
        require(checkpoint["geometry_status"] == checkpoint["status"] == "PASS", "Unknown person geometry outcome")

    by_id = {a["id"]: a for a in assets}
    run_stages = {r["id"]: r["stage"] for r in runs}
    successful_runs = {r["id"]: r["stage"] for r in runs if r["status"] == "success"}
    ffmpeg = shutil.which("ffmpeg") if args.decode else None
    if args.decode:
        require(ffmpeg, "--decode requires ffmpeg on PATH")
    for row in completion["assets"]:
        ordinal = row["ordinal"]
        require(prompts.get(row["prompt_id"]) == ordinal, f"BG{ordinal:02d}: prompt mismatch")
        background = by_id[row["background_id"]]; asset = by_id[row["composition_id"]]
        require(background in by_kind["background"].get(ordinal, []) and asset in by_kind["compose"].get(ordinal, [])
                and background["sha256"] == row["background_sha256"] and asset["sha256"] == row["composition_sha256"],
                f"BG{ordinal:02d}: registered asset mismatch")
        ref = asset["reference"]
        manifest_path = owned_file(ref["manifest_path"], runtime / "storage")
        manifest = json.loads(manifest_path.read_text())
        require(digest(manifest_path) == row["manifest_sha256"] == ref["manifest_sha256"], f"BG{ordinal:02d}: manifest digest mismatch")
        require(successful_runs.get(ref["processing_run_id"]) == "compose"
                and successful_runs.get(background["reference"]["processing_run_id"]) == "background"
                and run_stages.get(manifest["processing_run_id"]) == "compose", f"BG{ordinal:02d}: production run evidence mismatch")
        expected = {"schema": "factory.composition.v1", "status": "READY", "task_id": tid, "renderer": "VideoFusion Studio",
                    "person_asset_id": policy["person_asset_id"], "background_asset_id": background["id"],
                    "source_sha256": completion["source_sha256"], "rgb_sha256": completion["rgb_sha256"],
                    "alpha_sha256": completion["alpha_sha256"], "background_sha256": background["sha256"],
                    "output_sha256": asset["sha256"], "cutout_inference_executions": 0, "new_comfy_submissions": 0}
        require(asset["source_system"] == "VideoFusion Studio" and all(manifest.get(k) == v for k, v in expected.items())
                and manifest["full_decode_verified"] is True, f"BG{ordinal:02d}: native composition verification failed")
        source, media, timeline = (manifest[key] for key in ("source_media", "output_media", "timeline_validation"))
        require(media["codec"] == asset["codec"] == "h264" and source["frame_count"] == media["frame_count"] == timeline["frame_count"]
                and timeline["all_frame_timestamps_verified"] is True
                and timeline["decode_clock"]["continuous_dts_verified"] is True, f"BG{ordinal:02d}: codec or timeline mismatch")
        audio = manifest["audio_validation"]
        require(len(source["audio"]) == len(media["audio"]) and (not source["audio"] and audio is None
                or source["audio"] and audio["pcm_identical"] is True and timeline["audio_origins_identical"] is True
                and media["audio"][0]["codec_name"] == audio["codec"]), f"BG{ordinal:02d}: audio mismatch")
        name = f"{tid}__BG{ordinal:02d}__{asset['id']}.mp4"
        require(re.fullmatch(r"[A-Za-z0-9_-]+\.mp4", name) and names.get(name) == asset["sha256"], f"BG{ordinal:02d}: archive receipt filename/digest mismatch")
        output = owned_file(month / name, month)
        require(digest(output) == asset["sha256"], f"BG{ordinal:02d}: archived file digest mismatch")
        if ffmpeg:
            subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-xerror", "-i", str(output),
                            "-map", "0:v:0", "-map", "0:a?", "-f", "null", "-"], check=True, capture_output=True)

    return {**result, "status": "verified", "directory": str(month), "verified_mp4": 20,
            "geometry_status": checkpoint["geometry_status"], "second_composition_review": False,
            "provider": "VideoFusion Studio", "redecoded_archive": bool(ffmpeg)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--video-id")
    target.add_argument("--task-id")
    parser.add_argument("--runtime", type=Path, default=ROOT / ".runtime")
    parser.add_argument("--decode", action="store_true", help="Fully decode each archived MP4 again after verifying its hash and original decode evidence")
    args = parser.parse_args()
    try:
        result = verify(args.runtime.resolve(), args)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print(json.dumps({"status": "verification_failed", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 2 if result["status"] == "stopped" else 0


if __name__ == "__main__":
    raise SystemExit(main())
