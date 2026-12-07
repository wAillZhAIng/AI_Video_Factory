"""Verified import boundary for an embedded Jianying fine-matting export.

This module deliberately owns only the receipt-backed RGB/Alpha import.  It
does not expose manual upload, transform, composition, or any alternative
matting implementation.  Keeping it separate from retired editor code makes
the automatic Factory -> Jianying -> Factory handoff independent of that
historical surface.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

from fastapi import HTTPException

from app.domain import audit, find, new_id, now, task_stage
from app.integrations.asset_registry import file_hash, probe_media
from app.integrations.process_runner import ProcessRunner
from app.storage import StoragePaths


MAX_PIXELS = 8192 * 4096
IMPORT_HEARTBEAT_SECONDS = 5


class JianyingExportPersonImporter:
    """Register a verified pair of Jianying-exported FFV1 master tracks.

    The caller has already verified the immutable VideoFusion/Jianying packet
    and source binding.  This importer verifies the two copied tracks again,
    creates a normal Factory person asset, and leaves final handoff decisions
    to :mod:`videofusion_import`.  It never invokes a cutout model.
    """

    def __init__(self, production):
        self.production = production
        self.repository = production.repository
        self.settings = production.settings
        self.registry = production.registry
        self.runner = ProcessRunner()
        self.cancels = {}

    def _task(self, task_id):
        state = self.repository.state()
        task = find(state, "tasks", task_id)
        if task["execution_mode"] != "integration":
            raise HTTPException(409, "REAL_TASK_REQUIRED")
        if (task["status"] in {"PAUSED", "CANCELLED"}
                or task["context"].get("production", {}).get("requested_action") in {"pause", "cancel"}):
            raise HTTPException(409, "TASK_PAUSED_OR_CANCELLED")
        if any(row["task_id"] == task_id and row["status"] in {"queued", "running"}
               for row in state["runs"]):
            raise HTTPException(409, "TASK_ALREADY_RUNNING")
        if any(batch["status"] in {"QUEUED", "RUNNING"}
               and any(item["task_id"] == task_id and item["status"] in {"QUEUED", "RUNNING"}
                       for item in batch["items"])
               for batch in state["batches"]):
            raise HTTPException(409, "TASK_ALREADY_RUNNING")
        return task

    def _begin(self, task):
        run_id = new_id("run")
        directory = self.registry.allowed_path(
            Path(StoragePaths(self.settings.storage_root).task_paths(task["project_id"], task["id"])["person"]) / run_id
        )
        if not directory.is_relative_to(self.settings.storage_root.resolve()):
            raise ValueError("JIANYING_IMPORT_OUTPUT_OUTSIDE_FACTORY")
        directory.mkdir(parents=True, exist_ok=False)

        def change(state):
            current = find(state, "tasks", task["id"])
            run_context = current["context"].setdefault("jianying_export_import", {})
            run_context["job"] = {
                "run_id": run_id,
                "status": "RUNNING",
                "previous_status": current["status"],
                "previous_stage": current["current_stage"],
            }
            current["context"].setdefault("production", {}).update(active_run_id=run_id, active_stage="person")
            current.update(status="RUNNING", current_stage="person", updated_at=now())
            task_stage(state, task["id"], "person").update(status="running", start_time=now(), end_time=None, error=None)
            state["runs"].append({
                "id": run_id,
                "task_id": task["id"],
                "stage": "person",
                "provider": "VideoFusionPersonImport",
                "status": "running",
                "progress": 0,
                "logs": ["已开始核验剪映精细抠像导出的 RGB/Alpha。"],
                "created_at": now(),
                "started_at": now(),
                "last_heartbeat": now(),
            })

        self.repository.mutate(change)
        return run_id, directory

    def _phase(self, task_id, run_id, value):
        def change(state):
            run = find(state, "runs", run_id)
            run.update(status="running", started_at=run.get("started_at") or now(), last_heartbeat=now())
            run["resource_info"] = {**run.get("resource_info", {}), "jianying_export_import_phase": value}
            run["logs"].append("jianying_export_import " + value)
            job = find(state, "tasks", task_id)["context"].setdefault("jianying_export_import", {}).get("job")
            if isinstance(job, dict) and job.get("run_id") == run_id:
                job.update(status="RUNNING", phase=value)

        self.repository.mutate(change)

    async def _heartbeat(self, task_id, run_id):
        while True:
            await asyncio.sleep(IMPORT_HEARTBEAT_SECONDS)
            run = await asyncio.to_thread(self.repository.read_run, run_id)
            if not run or run["status"] not in {"queued", "running"}:
                return
            await asyncio.to_thread(self.repository.update_processing_run_event, task_id, run_id, {"last_heartbeat": now()})

    async def _execute(self, task_id, run_id, command, directory):
        await asyncio.to_thread(self._phase, task_id, run_id, "VERIFYING")
        loop = asyncio.get_running_loop()
        event_lock, event_futures = asyncio.Lock(), []

        async def persist_event(value):
            async with event_lock:
                await self.production._process_event(task_id, run_id, "person", value)

        def callback(value):
            # Never block the subprocess reader thread waiting on the main
            # event loop: a transient SQLite/API spike must not raise
            # TimeoutError and SIGKILL a healthy ffmpeg/evidence worker.
            event_futures.append(
                asyncio.run_coroutine_threadsafe(persist_event(dict(value)), loop)
            )

        try:
            process = await asyncio.to_thread(
                self.runner.run,
                command,
                cwd=self.settings.storage_root.resolve(),
                log_dir=directory / "logs",
                timeout_s=self.settings.legacy_video_timeout_seconds,
                on_event=callback,
                cancel_event=self.cancels.get(run_id),
            )
        finally:
            if event_futures:
                await asyncio.gather(
                    *(asyncio.wrap_future(future) for future in event_futures),
                    return_exceptions=True,
                )
        await asyncio.to_thread(
            self.repository.mutate,
            lambda state: find(state, "runs", run_id).update(
                exit_code=process.exit_code,
                pid=process.pid,
                duration_ms=process.duration_ms,
                termination_signal=process.termination_signal,
                timed_out=process.timed_out,
                resource_info=process.resource_info or {},
            ),
        )
        if process.exit_code:
            raise HTTPException(422, "JIANYING_EXPORT_IMPORT_PROCESS_FAILED")
        return process

    @staticmethod
    def _failure_text(failure):
        if not failure:
            return None
        detail = getattr(failure, "detail", None)
        text = str(detail if detail is not None else failure).strip()
        return (f"{type(failure).__name__}: {text}" if text else type(failure).__name__)[:2000]

    def _finish(self, task_id, run_id, *, failure=None):
        failure_text = self._failure_text(failure)
        def change(state):
            run = find(state, "runs", run_id)
            run.update(
                status="failed" if failure else "success",
                finished_at=now(),
                progress=100 if not failure else run["progress"],
                error_code="JIANYING_EXPORT_IMPORT_FAILED" if failure else None,
                error_message=failure_text,
                resource_info={**run.get("resource_info", {}),
                               "jianying_export_import_phase": "FAILED" if failure else "READY"},
            )
            task = find(state, "tasks", task_id)
            job = task["context"].setdefault("jianying_export_import", {}).get("job")
            if isinstance(job, dict) and job.get("run_id") == run_id:
                job.update(status="FAILED" if failure else "READY")
            if failure and task["status"] == "RUNNING":
                task.update(status="FAILED", current_stage="person", updated_at=now())
            production = task["context"].get("production", {})
            if production.get("active_run_id") == run_id:
                production.update(active_run_id=None, active_stage=None)
            task_stage(state, task_id, "person").update(
                status="failed" if failure else "success",
                end_time=now(),
                error=failure_text,
            )

        self.repository.mutate(change)

    async def import_exported_person(self, task_id, packet, max_track_bytes):
        """Copy and verify exported masters without invoking any matting model."""
        from app.integrations.videofusion_admission import _copy_checked

        async with self.production.start_lock:
            task = await asyncio.to_thread(self._task, task_id)
            run_id, directory = await asyncio.to_thread(self._begin, task)
        heartbeat = asyncio.create_task(self._heartbeat(task_id, run_id), name="jianying-export-import-" + run_id)
        try:
            paths = packet["_verified_paths"]
            rgb, alpha = directory / "RGB.mkv", directory / "Alpha.mkv"
            for name, target in (("rgb", rgb), ("alpha", alpha)):
                await asyncio.to_thread(
                    _copy_checked,
                    paths[f"person_{name}_video"],
                    target,
                    packet[f"person_{name}_sha256"],
                    max_track_bytes,
                )
            media, mask = await asyncio.gather(
                asyncio.to_thread(probe_media, rgb, count_frames=True),
                asyncio.to_thread(probe_media, alpha, count_frames=True),
            )
            if (media["codec"] != "ffv1" or media["pix_fmt"] != "gbrp16le"
                    or mask["codec"] != "ffv1" or mask["pix_fmt"] != "gray16le" or mask["audio"]
                    or not media["frame_count"] or media["fps"] <= 0
                    or media["width"] * media["height"] > MAX_PIXELS
                    or any(media[key] != mask[key] for key in ("width", "height", "frame_count"))
                    or abs(media["fps"] - mask["fps"]) > .001):
                raise HTTPException(422, "VIDEO_FUSION_EXPORTED_TRACKS_INVALID")
            asset = await self._finish_person_import(
                task,
                run_id,
                directory,
                rgb,
                alpha,
                media,
                track_hashes=(packet["person_rgb_sha256"], packet["person_alpha_sha256"]),
                track_metadata=(media, mask),
            )
            return {"asset": asset}
        except (HTTPException, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            await asyncio.to_thread(self._finish, task_id, run_id, failure=exc)
            if isinstance(exc, HTTPException):
                raise
            raise HTTPException(422, "VIDEO_FUSION_EXPORTED_TRACKS_INVALID") from exc
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)

    async def _finish_person_import(self, task, run_id, directory, rgb, alpha, media, *, track_hashes, track_metadata):
        task_id = task["id"]
        rgb_media, alpha_media = track_metadata
        black = directory / "Preview_black.mp4"
        common = ["ffmpeg", "-v", "error", "-nostdin", "-n", "-filter_threads", "0"]
        black_command = [
            *common,
            "-i", str(rgb), "-i", str(alpha),
            "-filter_complex_threads", "0", "-filter_complex",
            (f"[0:v]format=rgb24[r];[1:v]format=gray[a];[r][a]alphamerge[p];"
             f"color=black:s={media['width']}x{media['height']}:r={media['fps']}[b];"
             "[b][p]overlay,format=yuv420p[v]"),
            "-map", "[v]", "-map", "0:a?", "-frames:v", str(media["frame_count"]),
            "-c:v", "libx264", "-threads", "0", "-c:a", "aac",
            "-af", f"apad,atrim=duration={media['frame_count'] / media['fps']}", str(black),
        ]
        await self._execute(task_id, run_id, black_command, directory)
        evidence_command = [
            str(self.settings.quality_python), "-B",
            str(Path(__file__).with_name("jianying_export_evidence_worker.py")),
            "--directory", str(directory),
        ]
        await self._execute(task_id, run_id, evidence_command, directory)
        imported = json.loads((directory / "import_evidence.json").read_text(encoding="utf-8"))
        frame_hashes, time_mapping = directory / "frame_hashes.json", directory / "time_mapping.json"
        recipe = directory / "import_recipe.json"
        recipe.write_text(json.dumps({
            "schema": "factory.jianying-export-import.v1",
            "commands": [black_command, evidence_command],
            "jianying_exported_tracks_reused": True,
            # Read compatibility for an already-deployed packet validator. It
            # records the same immutable exported tracks, not a manual path.
            "videofusion_exported_tracks_reused": True,
        }, ensure_ascii=False), encoding="utf-8")
        rgb_hash, alpha_hash = track_hashes
        manifest = {
            "schema": "factory.foreground.v1",
            "status": "READY",
            "task_id": task_id,
            "context_id": task["context"]["task_context"]["context_id"],
            "processing_run_id": run_id,
            "execution_scope": "PRODUCTION",
            "full_decode_verified": True,
            "alpha_mode": "straight",
            "precision": {"RGB": "lossless FFV1 RGB16 storage", "Alpha": "Jianying-exported gray16le Alpha"},
            "rgb_source": "Jianying fine-matting exported uncomposited RGB",
            "source_path": str(rgb),
            "source_sha256": rgb_hash,
            "workflow_path": str(recipe),
            "workflow_sha256": file_hash(recipe),
            "workflow_source": "jianying_export_import",
            "alpha_source_path": str(alpha),
            "alpha_source_sha256": alpha_hash,
            "rgb_sha256": rgb_hash,
            "alpha_sha256": alpha_hash,
            "media": imported["media"],
            "rgb_media": rgb_media,
            "alpha_media": alpha_media,
            "presentation_timestamps_verified": imported["presentation_timestamps_verified"],
            "rgb_hashes_file": frame_hashes.name,
            "frame_hashes_sha256": file_hash(frame_hashes),
            "time_mapping_file": time_mapping.name,
            "time_mapping_sha256": file_hash(time_mapping),
            "previews": [{
                "background": "black", "filename": black.name, "sha256": file_hash(black),
                "full_decode_verified": True,
            }],
        }
        manifest_path = directory / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        reference = {
            "jianying_export_import": True,
            "alpha_path": str(alpha),
            "alpha_sha256": manifest["alpha_sha256"],
            "alpha_mode": "straight",
            "manifest_path": str(manifest_path),
            "source_sha256": manifest["source_sha256"],
            "workflow_sha256": manifest["workflow_sha256"],
            "frame_hashes_path": str(frame_hashes),
            "frame_hashes_sha256": manifest["frame_hashes_sha256"],
            "time_mapping_path": str(time_mapping),
            "time_mapping_sha256": manifest["time_mapping_sha256"],
            "preview_path": str(black),
            "preview_sha256": file_hash(black),
        }
        asset = await asyncio.to_thread(
            self.registry.register,
            task,
            {"path": str(rgb), "sha256": manifest["rgb_sha256"],
             "source_system": "VideoFusionPersonImport", "legacy_reference": reference},
            "person",
            run_id,
        )

        def select(state):
            current = find(state, "tasks", task_id)
            current["context"].setdefault("production", {}).update(
                current_person_asset_id=asset["id"], review_approved=False
            )
            current.update(status="WAITING_REVIEW", current_stage="review", updated_at=now())
            task_stage(state, task_id, "review").update(status="waiting_review")
            state["reviews"].append({
                "id": new_id("review"),
                "task_id": task_id,
                "asset_id": asset["id"],
                "status": "pending",
                "issues": ["VIDEOFUSION_IMPORT_PENDING"],
                "note": "",
            })
            audit(state, "videofusion.person_import_staged", asset["id"],
                  "已验证剪映精细抠像导出的 RGB/Alpha，等待绑定不可变交接回执。", task_id)

        self.repository.mutate(select)
        await asyncio.to_thread(self._finish, task_id, run_id)
        return asset
