import hashlib
import json
import math
import mimetypes
import os
import shutil
import subprocess
import sys
import threading
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app import models as m
from app.domain import new_id, now
from app.integrations.process_runner import ProcessRunner
from app.integrations.videofusion_source_evidence import (
    factory_operator_source_adopted, factory_watermark_source_approved, operator_source_adopted, source_admission_kind,
)
from app.integrations.videofusion_contract import automatic_handoff_evidence_valid


FAMILY_ASSET_REFERENCE_KEYS = frozenset({"asset_id", "output_asset_id", "parent_asset_id", "parent_person_asset_id", "origin_person_asset_id",
    "person_asset_id", "background_asset_id", "composition_asset_id", "source_asset_id",
    "superseded_by_person_asset_id"})

# These containers belonged exclusively to retired Factory cutout/repair
# implementations.  They remain untouched historical evidence, but must not
# contribute an ownership edge, block a current deletion, or be rewritten as
# part of a current asset-family operation.
RETIRED_CONTEXT_KEYS = frozenset({
    "ai_cutout_jobs",
    "ai_cleanup_resume_attempts",
    "matte_repairs",
    "composition_time_repair",
    "composition_time_repair_history",
})

# A registered foreground is admissible only when it was emitted by the
# embedded Jianying fine-matting path.  This avoids treating the shared
# ``factory.foreground.v1`` manifest envelope as permission to re-register a
# retired Factory/Comfy/SAM/manual foreground result.
JIANYING_PERSON_SOURCES = frozenset({"VideoFusionPersonImport", "VideoFusionStudio"})


_FILE_HASH_CACHE_LOCK = threading.Lock()
_FILE_HASH_CACHE: dict[tuple[str, int, int, int], str] = {}
_FILE_HASH_CACHE_MIN_BYTES = 4 * 1024 * 1024
_FILE_HASH_CACHE_MAX_ENTRIES = 512


def file_hash(path):
    target = Path(path)
    cache_key = None
    try:
        st = target.stat()
        if st.st_size >= _FILE_HASH_CACHE_MIN_BYTES:
            cache_key = (str(target.resolve()), st.st_size, st.st_mtime_ns, st.st_ino)
            with _FILE_HASH_CACHE_LOCK:
                cached = _FILE_HASH_CACHE.get(cache_key)
                if cached is not None:
                    return cached
    except OSError:
        cache_key = None
    digest = hashlib.sha256()
    with target.open("rb") as handle:
        for chunk in iter(lambda: handle.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    result = digest.hexdigest()
    if cache_key is not None:
        with _FILE_HASH_CACHE_LOCK:
            if len(_FILE_HASH_CACHE) >= _FILE_HASH_CACHE_MAX_ENTRIES:
                _FILE_HASH_CACHE.pop(next(iter(_FILE_HASH_CACHE)))
            _FILE_HASH_CACHE[cache_key] = result
    return result


def probe_media(path, *, count_frames=False):
    path = Path(path)
    if not path.is_file() or not path.stat().st_size:
        raise ValueError("OUTPUT_NOT_FOUND")
    process = subprocess.run(["ffprobe", "-v", "error", *(["-threads", "0", "-count_frames"] if count_frames else []), "-show_streams", "-show_format", "-of", "json", str(path)],
                             shell=False, capture_output=True, text=True, check=True, timeout=1800 if count_frames else 30)
    if count_frames and process.stderr.strip():
        raise ValueError("MEDIA_FULL_DECODE_FAILED")
    data = json.loads(process.stdout)
    stream = next((row for row in data["streams"] if row["codec_type"] == "video"), None)
    if not stream or not stream.get("width") or not stream.get("height"):
        raise ValueError("MEDIA_STREAM_INVALID")
    rate = stream.get("avg_frame_rate", "0/0")
    if rate == "0/0":
        rate = stream.get("r_frame_rate", "0/0")
    fps = float(Fraction(rate)) if rate != "0/0" else 0
    frame_count = int(stream.get("nb_read_frames") or stream.get("nb_frames")) if str(stream.get("nb_read_frames") or stream.get("nb_frames", "")).isdigit() else None
    container_duration = float(data.get("format", {}).get("duration") or 0)
    duration = float(stream.get("duration") or (frame_count / fps if count_frames and frame_count and fps else container_duration))
    return {"width": stream["width"], "height": stream["height"], "fps": fps,
            "r_frame_rate": stream.get("r_frame_rate"), "avg_frame_rate": stream.get("avg_frame_rate"),
            "duration": duration, "container_duration": container_duration, "video_start_time": stream.get("start_time"),
            "codec": stream.get("codec_name", "UNKNOWN"), "frame_count": frame_count,
            "pix_fmt": stream.get("pix_fmt"), "bits_per_raw_sample": stream.get("bits_per_raw_sample"),
            "audio": [{key: row.get(key) for key in ("codec_name", "sample_rate", "channels", "start_time", "duration")} for row in data["streams"] if row["codec_type"] == "audio"]}


class AssetRegistry:
    def __init__(self, repository, settings):
        self.repository, self.settings = repository, settings
        self.alpha_preview_lock = threading.RLock()
        self.asset_archive = None

    def storage_usage(self):
        root = self.settings.storage_root.resolve()
        logical_bytes, allocated_bytes, file_count, errors, inodes = 0, 0, 0, [], set()
        for path in root.rglob("*"):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                stat = path.stat()
                logical_bytes += stat.st_size
                file_count += 1
                identity = (stat.st_dev, stat.st_ino)
                if identity not in inodes:
                    allocated_bytes += stat.st_blocks * 512
                    inodes.add(identity)
            except OSError as exc:
                errors.append({"path": str(path), "error": exc.strerror or str(exc)})
        disk = shutil.disk_usage(root)
        return {"root": str(root), "status": "PARTIAL" if errors else "PASS", "logical_bytes": logical_bytes,
                "allocated_bytes": allocated_bytes, "file_count": file_count, "disk_free_bytes": disk.free,
                "disk_total_bytes": disk.total, "errors": errors[:10], "checked_at": now()}

    def deletion_statuses(self, *, scope="production", asset_ids=None):
        visible = self.repository.state(scope=scope)["assets"]
        if asset_ids is not None:
            selected = set(asset_ids)
            visible = [asset for asset in visible if asset["id"] in selected]
        state = self.repository.state()
        with self.repository.lock, Session(self.repository.engine) as session:
            return [self._deletion_plan(asset, state, session) for asset in visible]

    def deletion_status(self, asset_id, *, scope="production"):
        visible = self.repository.state(scope=scope)["assets"]
        asset = next((row for row in visible if row["id"] == asset_id), None)
        if not asset:
            raise HTTPException(404, "资产不存在或不属于当前素材视图")
        with self.repository.lock, Session(self.repository.engine) as session:
            return self._deletion_plan(asset, self.repository.state(), session)

    @staticmethod
    def _contains_identifier(value, identifier):
        if isinstance(value, dict):
            return any(AssetRegistry._contains_identifier(item, identifier) for item in value.values())
        if isinstance(value, list):
            return any(AssetRegistry._contains_identifier(item, identifier) for item in value)
        return value == identifier

    @staticmethod
    def _contains_current_context_identifier(value, identifier):
        """Search current task context without interpreting retired cutout state."""
        if isinstance(value, dict):
            return any(AssetRegistry._contains_current_context_identifier(item, identifier)
                       for key, item in value.items() if key not in RETIRED_CONTEXT_KEYS)
        if isinstance(value, list):
            return any(AssetRegistry._contains_current_context_identifier(item, identifier) for item in value)
        return value == identifier

    def _asset_files(self, asset, *, diagnostic_preview_index=None):
        reference = asset.get("legacy_reference", {})
        values = [asset.get("external_path") or asset.get("storage_path")]
        values.extend(reference[key] for key in ("alpha_path", "manifest_path", "preview_path", "thumbnail_path",
            "frame_hashes_path", "time_mapping_path", "source_binding_path") if isinstance(reference.get(key), str))
        paths = {Path(value).absolute() for value in values if value}
        manifest = reference.get("manifest_path")
        if manifest and Path(manifest).is_file():
            manifest_path = Path(manifest).absolute()
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            for row in data.get("previews", []):
                filename = row.get("filename")
                if filename:
                    path = (manifest_path.parent / filename).absolute()
                    if not path.resolve().is_relative_to(manifest_path.parent.resolve()):
                        raise ValueError("ASSET_PREVIEW_PATH_OUTSIDE_MANIFEST")
                    paths.add(path)
        if diagnostic_preview_index is not None:
            if diagnostic_preview_index["error"]:
                raise ValueError("DIAGNOSTIC_PREVIEW_INDEX_UNVERIFIED")
            paths.update(diagnostic_preview_index["files"].get(asset["id"], ()))
        else:
            cache = self.settings.storage_root / "diagnostic_previews"
            if cache.is_dir():
                for result in cache.glob("*/preview.json"):
                    data = json.loads(result.read_text(encoding="utf-8"))
                    if data.get("inputs", {}).get("asset_id") == asset["id"]:
                        paths.update(path.absolute() for path in result.parent.rglob("*") if path.is_file())
        return paths

    def _diagnostic_preview_file_index(self, asset_ids):
        index = {"files": {}, "error": None}
        cache = self.settings.storage_root / "diagnostic_previews"
        try:
            if cache.is_dir():
                for result in cache.glob("*/preview.json"):
                    data = json.loads(result.read_text(encoding="utf-8"))
                    if not isinstance(data, dict) or not isinstance(data.get("inputs", {}), dict):
                        raise ValueError("DIAGNOSTIC_PREVIEW_METADATA_INVALID")
                    identifier = data.get("inputs", {}).get("asset_id")
                    if isinstance(identifier, str) and identifier in asset_ids:
                        index["files"].setdefault(identifier, set()).update(
                            path.absolute() for path in result.parent.rglob("*") if path.is_file())
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            # The previous per-asset scan also could not establish complete ownership.
            index["error"] = "DIAGNOSTIC_PREVIEW_INDEX_UNVERIFIED"
        return index

    @staticmethod
    def _file_writers(paths):
        if os.name == "nt" and paths:
            raise ValueError("WINDOWS_WRITER_PROBE_NOT_AVAILABLE")
        executable = shutil.which("lsof")
        if not executable or not paths:
            return []
        targets, identities = set(), set()
        for path in set(map(Path, paths)):
            targets.update((str(path.absolute()), str(path.resolve())))
            stat = path.stat()
            identities.add((stat.st_dev, stat.st_ino))
        result = subprocess.run([executable, "-nP", "-w", "-F0pafnDi"], shell=False,
                                capture_output=True, text=True, timeout=10)
        if result.returncode != 0:
            raise ValueError("FILE_LOCK_CHECK_FAILED")
        writers, pid, descriptor = set(), None, {}

        def observe():
            if (pid and descriptor.get("access") in {"w", "u"}
                    and (descriptor.get("name") in targets or (descriptor.get("device"), descriptor.get("inode")) in identities)):
                writers.add(pid)

        for field in result.stdout.split("\0"):
            field = field.lstrip("\n")
            if not field:
                continue
            key, value = field[0], field[1:]
            if key in {"p", "f"}:
                observe()
                descriptor = {}
                if key == "p":
                    pid = value
            elif key == "a":
                descriptor["access"] = value
            elif key == "n":
                descriptor["name"] = value
            elif key == "D":
                descriptor["device"] = int(value, 0)
            elif key == "i":
                descriptor["inode"] = int(value)
        observe()
        return sorted(writers)

    def _deletion_plan(self, asset, state, session, *, check_writers=True, file_paths=None, path_owners=None, path_errors=None, family=False, stale_source_files=None, context_task_references=None):
        reasons, warnings, references = [], [], []
        retained_paths = set()
        root = self.settings.storage_root.resolve()
        declared_root = self.settings.storage_root.absolute()
        task = next((row for row in state["tasks"] if row["id"] == asset["task_id"]), None)

        def protect(code, kind, identifier):
            (reasons if code in {"RUNNING", "FILE_IN_USE", "FILE_LOCK_CHECK_FAILED", "WINDOWS_WRITER_PROBE_NOT_AVAILABLE", "EXTERNAL_LEGACY_FILE", "SYMLINK_FILE_PROTECTED", "INVALID_FILE_TARGET", "REFERENCE_FILES_UNVERIFIED", "FILE_PLAN_UNVERIFIED", "FILE_ACCESS_ERROR", "MEDIA_DELETED"} else warnings).append(code)
            references.append({"type": kind, "id": identifier, "reason": code})

        if asset.get("status") == "MEDIA_DELETED":
            protect("MEDIA_DELETED", "asset", asset["id"])

        active_runs = [row for row in state["runs"] if row["task_id"] == asset["task_id"] and row["status"].lower() in {"queued", "running", "verifying"}]
        for run in active_runs:
            protect("RUNNING", "run", run["id"])
        for batch in state["batches"]:
            if asset["task_id"] in batch["task_ids"] and batch["status"].upper() in {"QUEUED", "RUNNING", "PAUSED", "WAITING", "WAITING_MANUAL", "WAITING_REVIEW"}:
                protect("ACTIVE_PRODUCTION", "batch", batch["id"])
        if task and task["status"].upper() in {"COLLECTING", "RUNNING"}:
            protect("ACTIVE_PRODUCTION", "task", task["id"])
        peers = [row for row in state["assets"] if row["task_id"] == asset["task_id"]
                 and row["type"] == asset["type"] and row["registry_status"] == "registered"]
        if asset["type"] in {"background", "compose", "final"}:
            peers = [row for row in peers if row.get("legacy_reference", {}).get("prompt_id") == asset.get("legacy_reference", {}).get("prompt_id")]
        latest = max(peers, key=lambda row: (row.get("legacy_reference", {}).get("version", 0), row["created_at"], row["id"]), default=None)
        history = bool(latest and latest["id"] != asset["id"] and asset["type"] in {"person", "compose", "final", "background"})
        if asset["registry_status"] == "mock" or not task or task["execution_mode"] != "integration":
            protect("PROTECTED_HISTORY_RECORD", "asset", asset["id"])
        if history:
            protect("HISTORY_VERSION", "asset", asset["id"])
        if latest and latest["id"] == asset["id"] and asset["type"] in {"person", "compose", "final"}:
            protect("CURRENT_PERSON_ASSET" if asset["type"] == "person" else "CURRENT_COMPOSITION_ASSET", "task", asset["task_id"])
        for other in state["assets"]:
            if other["id"] != asset["id"] and self._contains_identifier(other.get("legacy_reference", {}), asset["id"]):
                protect("REFERENCED", "asset", other["id"])
            if asset["type"] == "source" and asset.get("sha256") and other["type"] == "person" and other.get("legacy_reference", {}).get("source_sha256") == asset["sha256"]:
                protect("REFERENCED", "asset", other["id"])
        if context_task_references is None:
            for other_task in state["tasks"]:
                if self._contains_current_context_identifier(other_task.get("context", {}), asset["id"]):
                    protect("REFERENCED", "task", other_task["id"])
        else:
            for task_id in context_task_references.get(asset["id"], ()):
                protect("REFERENCED", "task", task_id)
        for key in ("reviews", "quality_assessments", "publishing"):
            for row in state[key]:
                if row.get("asset_id") == asset["id"] or row.get("video_id") == asset["id"]:
                    protect("REFERENCED", key, row["id"])
        background_ids = list(session.scalars(select(m.BackgroundAsset.id).where(m.BackgroundAsset.asset_id == asset["id"])))
        for row in session.scalars(select(m.CompositionAsset)):
            if row.asset_id != asset["id"] and (row.person_asset_id == asset["id"] or row.background_id in background_ids):
                protect("REFERENCED", "composition", row.id)
                protect("REFERENCED", "task", row.task_id)
        if asset["type"] == "source":
            for source in session.scalars(select(m.SourceVideo)):
                if source.sha256 == asset.get("sha256") and session.scalar(select(m.Task.id).where(m.Task.source_video_id == source.id)):
                    protect("REFERENCED", "source_video", source.id)
        try:
            if file_paths is not None and asset["id"] in (path_errors or {}):
                raise ValueError("FILE_PLAN_UNVERIFIED")
            paths = (file_paths[asset["id"]] if file_paths is not None else
                set() if asset["type"] == "source_candidate" or asset["registry_status"] == "mock" else self._asset_files(asset))
            for path in paths:
                boundaries = (declared_root, self.settings.legacy_tiktok_auto_root.absolute(), self.settings.legacy_video_auto_root.absolute(),
                    (Path.home() / "Downloads").absolute(), *(candidate.absolute() for candidate in self.settings.readonly_asset_roots)) if family else (root, declared_root)
                if any(item.is_symlink() for item in [path, *path.parents] if any(item.is_relative_to(boundary) for boundary in boundaries)):
                    protect("SYMLINK_FILE_PROTECTED", "path", str(path))
                if not path.resolve().is_relative_to(root) or path.resolve() == root:
                    if family:
                        error = self._family_external_file_error(asset, path)
                        if error:
                            retained = (stale_source_files or {}).get(str(path.resolve()))
                            if (error == "MEDIA_IDENTITY_MISMATCH" and retained
                                    and asset["id"] in {row["asset_id"] for row in retained["recorded_asset_sha256s"]}):
                                warnings.append("KEEP_IDENTITY_MISMATCH_FILE")
                                references.append({"type": "path", "id": str(path), "reason": "KEEP_IDENTITY_MISMATCH_FILE"})
                            else:
                                reasons.append(error)
                                references.append({"type": "path", "id": str(path), "reason": error})
                    else:
                        protect("EXTERNAL_LEGACY_FILE", "path", str(path))
                if path.exists() and not path.is_file():
                    protect("INVALID_FILE_TARGET", "path", str(path))
            if path_owners is not None:
                registered = {row["id"] for row in state["assets"] if row["registry_status"] == "registered" and row["id"] != asset["id"]}
                for identifier in sorted(registered & (path_errors or {}).keys()):
                    protect("REFERENCE_FILES_UNVERIFIED", "asset", identifier)
                shared_by_owner = {}
                for path in paths:
                    for identifier in path_owners.get(("path", str(path.resolve())), set()) & registered:
                        shared_by_owner.setdefault(identifier, set()).add(path)
                for identifier, shared in sorted(shared_by_owner.items()):
                    protect("SHARED_FILE", "asset", identifier)
                    retained_paths.update(shared)
            else:
                for other in state["assets"]:
                    if other["id"] == asset["id"] or other["registry_status"] != "registered":
                        continue
                    try:
                        other_paths = {path.resolve() for path in self._asset_files(other)}
                        shared = {path for path in paths if path.resolve() in other_paths}
                    except (OSError, ValueError, TypeError):
                        protect("REFERENCE_FILES_UNVERIFIED", "asset", other["id"])
                        continue
                    if shared:
                        protect("SHARED_FILE", "asset", other["id"])
                        retained_paths.update(shared)
        except (OSError, ValueError, TypeError):
            paths = set()
            protect("FILE_PLAN_UNVERIFIED", "asset", asset["id"])
        files = []
        for path in sorted(paths):
            try:
                stat = path.stat() if path.is_file() else None
                files.append({"path": str(path), "exists": stat is not None, "size": stat.st_size if stat else 0,
                              "mtime_ns": stat.st_mtime_ns if stat else None,
                              "allocated_bytes": stat.st_blocks * 512 if stat else 0, "link_count": stat.st_nlink if stat else 0,
                              "shared": path in retained_paths, "action": "KEEP_SHARED" if path in retained_paths else "DELETE"})
                retained = (stale_source_files or {}).get(str(path.resolve()))
                if retained:
                    files[-1].update(retained, action="KEEP_IDENTITY_MISMATCH_FILE")
            except OSError:
                protect("FILE_ACCESS_ERROR", "path", str(path))
        for path in paths:
            for product in state["products"]:
                if product.get("image") and Path(product["image"]).is_absolute() and Path(product["image"]).resolve() == path.resolve():
                    protect("REFERENCED", "product", product["id"])
                    retained_paths.add(path)
            if context_task_references is None:
                for other_task in state["tasks"]:
                    if self._contains_current_context_identifier(other_task.get("context", {}), str(path)):
                        protect("REFERENCED", "task", other_task["id"])
            else:
                for task_id in context_task_references.get(str(path), ()):
                    protect("REFERENCED", "task", task_id)
        affected_task_ids = {asset["task_id"]}
        affected_task_ids.update(row["id"] for row in references if row["type"] == "task")
        affected_task_ids.update(other["task_id"] for other in state["assets"] if any(row["id"] == other["id"] and row["type"] == "asset" for row in references))
        affected_task_ids.update(row["task_id"] for row in state["runs"] if any(ref["type"] == "run" and ref["id"] == row["id"] for ref in references))
        for key in ("reviews", "quality_assessments", "publishing"):
            affected_task_ids.update(row["task_id"] for row in state[key] if any(ref["type"] == key and ref["id"] == row["id"] for ref in references))
        for run in state["runs"]:
            if run["task_id"] in affected_task_ids and run["status"].lower() in {"queued", "running", "verifying"}:
                protect("RUNNING", "run", run["id"])
        for item in files:
            if Path(item["path"]) in retained_paths and item["action"] != "KEEP_IDENTITY_MISMATCH_FILE":
                item.update(shared=True, action="KEEP_SHARED")
        if not reasons and check_writers:
            try:
                for pid in self._file_writers([Path(item["path"]) for item in files if item["exists"] and item["action"] == "DELETE"]):
                    protect("FILE_IN_USE", "process", pid)
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                code = "WINDOWS_WRITER_PROBE_NOT_AVAILABLE" if str(exc) == "WINDOWS_WRITER_PROBE_NOT_AVAILABLE" else "FILE_LOCK_CHECK_FAILED"
                protect(code, "asset", asset["id"])
        reasons = list(dict.fromkeys(reasons))
        warnings = list(dict.fromkeys(warnings))
        references = list({(row["type"], row["id"], row["reason"]): row for row in references}.values())
        fingerprint = hashlib.sha256(json.dumps({"asset": asset, "files": files, "reasons": reasons, "warnings": warnings, "references": references}, sort_keys=True).encode()).hexdigest()
        return {"asset_id": asset["id"], "can_delete": not reasons,
                "can_delete_history": not reasons, "history_version": history,
                "status": reasons[0] if reasons else warnings[0] if warnings else "UNREFERENCED",
                "reasons": reasons, "warnings": warnings, "references": references, "files": files,
                "requires_impact_confirmation": bool(warnings), "affected_task_ids": sorted(affected_task_ids),
                "bytes_to_release": sum(row["size"] for row in files if row["action"] == "DELETE"),
                "retained_shared_bytes": sum(row["size"] for row in files if row["action"] == "KEEP_SHARED"),
                "allocated_bytes_reclaim_estimate": sum(row["allocated_bytes"] for row in files if row["link_count"] == 1 and row["action"] == "DELETE"), "fingerprint": fingerprint}

    def delete_asset(self, asset_id, fingerprint, *, confirmed=False, impact_confirmed=False):
        try:
            return self._delete_asset(asset_id, fingerprint, confirmed=confirmed, impact_confirmed=impact_confirmed)
        except HTTPException as exc:
            if not self._record_deletion_failure(asset_id, exc.detail) and isinstance(exc.detail, dict):
                exc.detail["audit_error"] = "DELETE_AUDIT_UNAVAILABLE"
            raise

    def _record_deletion_failure(self, asset_id, detail):
        try:
            with self.repository.lock, Session(self.repository.engine) as session:
                asset = session.get(m.VideoAsset, asset_id)
                identity = session.get(m.AssetIdentity, asset_id)
                session.add(m.AuditLog(id=new_id("audit"), task_id=asset.task_id if asset else identity.task_id if identity else None,
                    action="asset.delete_failed", entity_id=asset_id, message=json.dumps({"status": "FAILED", "error": detail}, ensure_ascii=False),
                    created_at=datetime.fromisoformat(now())))
                session.commit()
            return True
        except (SQLAlchemyError, RuntimeError):
            return False

    def _delete_asset(self, asset_id, fingerprint, *, confirmed=False, impact_confirmed=False):
        if not confirmed:
            raise HTTPException(422, {"code": "DELETE_CONFIRMATION_REQUIRED", "message": "请明确确认删除素材记录和 Factory 留存媒体；任务、审核与删除审计保留"})
        moved = []
        with self.alpha_preview_lock, self.repository.lock, Session(self.repository.engine) as session:
            state = self.repository._read(session)
            asset = next((row for row in state["assets"] if row["id"] == asset_id), None)
            if not asset:
                raise HTTPException(404, "资产不存在或已删除")
            plan = self._deletion_plan(asset, state, session)
            if not plan["can_delete"]:
                raise HTTPException(409, {"code": plan["status"], "message": "相关运行尚未结束或文件不在可安全删除范围；请等待运行完成后重新检查。旧系统/外部文件继续只读。", "references": plan["references"]})
            if plan["fingerprint"] != fingerprint:
                raise HTTPException(409, {"code": "DELETE_PLAN_CHANGED", "message": "文件或引用已变化，请刷新后重新确认"})
            if plan["requires_impact_confirmation"] and not impact_confirmed:
                raise HTTPException(422, {"code": "DELETE_IMPACT_CONFIRMATION_REQUIRED", "message": "请确认历史引用可能失去该素材；共享文件会保留，正在运行的文件不会删除", "references": plan["references"], "affected_task_ids": plan["affected_task_ids"]})
            disk_free_before = shutil.disk_usage(self.settings.storage_root).free
            quarantine = self.settings.storage_root / ".asset-delete" / uuid4().hex
            recovery_manifest = quarantine / "deletion.json"
            pending_manifest = quarantine / "deletion.pending.json"
            try:
                for index, item in enumerate(plan["files"]):
                    source = Path(item["path"])
                    if item["exists"] and item["action"] == "DELETE":
                        quarantine.mkdir(parents=True, exist_ok=True)
                        target = quarantine / str(index)
                        pending_manifest.write_text(json.dumps({"asset_id": asset_id, "fingerprint": fingerprint,
                            "state": "STAGING", "moves": [{"source": str(original), "target": str(staged)} for original, staged in [*moved, (source, target)]]}), encoding="utf-8")
                        os.replace(pending_manifest, recovery_manifest)
                        os.replace(source, target)
                        moved.append((source, target))
                deleted_at = now()
                identity = session.get(m.AssetIdentity, asset_id)
                identity.deleted_at = datetime.fromisoformat(deleted_at)
                identity.deletion_snapshot = {"asset": asset, "fingerprint": fingerprint, "files": plan["files"],
                    "references": plan["references"], "impact_confirmed": impact_confirmed, "status": "CLEANUP_PENDING"}
                session.delete(session.get(m.VideoAsset, asset_id))
                audit_id = new_id("audit")
                session.add(m.AuditLog(id=audit_id, task_id=asset["task_id"], action="asset.delete", entity_id=asset_id,
                    message=json.dumps({"name": asset["name"], "sha256": asset.get("sha256"), "files": plan["files"], "bytes": plan["bytes_to_release"], "references": plan["references"], "affected_task_ids": plan["affected_task_ids"], "impact_confirmed": impact_confirmed, "record_deleted": True, "status": "CLEANUP_PENDING"}, ensure_ascii=False), created_at=datetime.fromisoformat(deleted_at)))
                session.commit()
            except Exception as exc:
                session.rollback()
                restore_errors = []
                for source, target in reversed(moved):
                    try:
                        if target.exists():
                            os.replace(target, source)
                    except OSError as restore_error:
                        restore_errors.append({"source": str(source), "quarantined_path": str(target), "error": restore_error.strerror or str(restore_error)})
                pending_manifest.unlink(missing_ok=True)
                if not restore_errors:
                    recovery_manifest.unlink(missing_ok=True)
                    if quarantine.exists():
                        quarantine.rmdir()
                failure = {"code": "ASSET_DELETE_FAILED", "message": f"删除未完成；素材记录已保留。{type(exc).__name__}",
                    "restore_errors": restore_errors, "recovery_manifest": str(recovery_manifest) if restore_errors else None}
                raise HTTPException(500, failure) from None
        cleanup_errors = []
        released = 0
        deleted_allocated = 0
        for source, target in moved:
            try:
                stat = target.stat()
                target.unlink()
                released += stat.st_size
                if stat.st_nlink == 1:
                    deleted_allocated += stat.st_blocks * 512
            except OSError as exc:
                cleanup_errors.append({"path": str(target), "error": exc.strerror or str(exc)})
        if quarantine.exists() and not cleanup_errors:
            recovery_manifest.unlink(missing_ok=True)
            quarantine.rmdir()
        result = {"asset_id": asset_id, "status": "DELETED" if not cleanup_errors else "DELETED_WITH_CLEANUP_ERROR",
                "record_deleted": True, "registry_status": "DELETED", "original_files_absent": all(not Path(row["path"]).exists() for row in plan["files"] if row["action"] == "DELETE"),
                "shared_files_preserved": all(Path(row["path"]).is_file() for row in plan["files"] if row["action"] == "KEEP_SHARED" and row["exists"]),
                "retained_shared_bytes": plan["retained_shared_bytes"],
                "released_bytes": released, "cleanup_errors": cleanup_errors, "audit_preserved": True,
                "deleted_allocated_bytes": deleted_allocated, "disk_free_before": disk_free_before,
                "disk_free_after": shutil.disk_usage(self.settings.storage_root).free,
                "affected_task_ids": plan["affected_task_ids"], "affected_asset_ids": [asset_id]}
        with self.repository.lock, Session(self.repository.engine) as session:
            identity = session.get(m.AssetIdentity, asset_id)
            identity.deletion_snapshot = {**identity.deletion_snapshot, "result": result, "status": result["status"]}
            audit = session.get(m.AuditLog, audit_id)
            audit.message = json.dumps({**json.loads(audit.message), **result}, ensure_ascii=False)
            session.commit()
        return result

    def bulk_delete(self, items):
        results, validated = [], []
        with self.alpha_preview_lock, self.repository.lock, Session(self.repository.engine) as session:
            state = self.repository._read(session)
            assets = {asset["id"]: asset for asset in state["assets"]}
            for item in items:
                asset = assets.get(item.asset_id)
                plan = self._deletion_plan(asset, state, session) if asset else None
                if not item.confirmed or plan and plan["requires_impact_confirmation"] and not item.impact_confirmed:
                    results.append({"asset_id": item.asset_id, "status": "FAILED", "code": "DELETE_CONFIRMATION_REQUIRED", "message": "请明确确认媒体删除及引用影响"})
                elif not plan or not plan["can_delete"] or plan["fingerprint"] != item.fingerprint:
                    results.append({"asset_id": item.asset_id, "status": "FAILED", "code": plan["status"] if plan and not plan["can_delete"] else "DELETE_PLAN_CHANGED", "message": "文件或引用已变化，或文件不在可删除范围；请重新检查"})
                else:
                    validated.append(item)
            for failure in results:
                self._record_deletion_failure(failure["asset_id"], failure)
            for item in validated:
                current = next((asset for asset in self.repository.state()["assets"] if asset["id"] == item.asset_id), None)
                if current is None:
                    results.append({"asset_id": item.asset_id, "status": "FAILED", "code": "ASSET_ALREADY_DELETED", "released_bytes": 0})
                    continue
                try:
                    plan = self._deletion_plan(current, self.repository.state(), session)
                    results.append(self.delete_asset(item.asset_id, plan["fingerprint"], confirmed=True, impact_confirmed=item.impact_confirmed))
                except HTTPException as exc:
                    detail = exc.detail if isinstance(exc.detail, dict) else {"message": exc.detail}
                    results.append({"asset_id": item.asset_id, "status": "FAILED", "http_status": exc.status_code, **detail})
        return {"results": results, "deleted": sum(row["status"] == "DELETED" for row in results),
                "failed": sum(row["status"] != "DELETED" for row in results)}

    @staticmethod
    def _record_snapshot(row):
        return {column.name: value.isoformat() if isinstance(value, datetime) else value
                for column in row.__table__.columns for value in [getattr(row, column.name)]}

    @staticmethod
    def _family_ids(value):
        if isinstance(value, dict):
            result = set()
            for key, item in value.items():
                if key in RETIRED_CONTEXT_KEYS:
                    continue
                if key in FAMILY_ASSET_REFERENCE_KEYS and isinstance(item, str):
                    result.add(item)
                result.update(AssetRegistry._family_ids(item))
            return result
        if isinstance(value, list):
            return set().union(*(AssetRegistry._family_ids(item) for item in value)) if value else set()
        return set()

    def _family_external_file_error(self, asset, path):
        primary = Path(asset.get("external_path") or asset.get("storage_path")).absolute()
        media_suffixes = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".avif", ".tif", ".tiff", ".exr", ".wav", ".mp3"}
        roots = (self.settings.legacy_tiktok_auto_root / "downloads", self.settings.legacy_video_auto_root / "output",
            Path.home() / "Downloads", *self.settings.readonly_asset_roots)
        if (asset.get("registry_status") != "registered" or ".." in path.parts or not path.is_absolute()
                or not any(path.resolve().is_relative_to(candidate.resolve()) and path.resolve() != candidate.resolve()
                    for candidate in roots if candidate.resolve() not in {Path(candidate.anchor), Path.home()})):
            return "EXTERNAL_FILE_OWNERSHIP_UNVERIFIED"
        if primary.suffix.lower() not in media_suffixes:
            return "EXTERNAL_FILE_OWNERSHIP_UNVERIFIED"
        if path == primary:
            if not asset.get("sha256"):
                return "EXTERNAL_FILE_OWNERSHIP_UNVERIFIED"
            if path.is_file() and file_hash(path) != asset["sha256"]:
                return "MEDIA_IDENTITY_MISMATCH"
        else:
            reference = asset.get("legacy_reference", {})
            hashes = [reference.get(key.removesuffix("_path") + "_sha256") for key, value in reference.items()
                if key.endswith("_path") and isinstance(value, str) and Path(value).absolute() == path]
            if (not path.resolve().is_relative_to(primary.parent.resolve()) or not any(hashes)
                    or path.suffix.lower() not in media_suffixes | {".json", ".csv", ".npy", ".npz", ".txt", ".log", ".srt"}):
                return "EXTERNAL_FILE_OWNERSHIP_UNVERIFIED"
            if path.is_file() and file_hash(path) not in hashes:
                return "MEDIA_IDENTITY_MISMATCH"
        return None

    @staticmethod
    def _detach_family(value, identifiers, *, preserve_operations=False):
        if isinstance(value, dict):
            if preserve_operations and AssetRegistry._family_operation_container(value):
                return value
            result = {}
            for key, item in value.items():
                if key in RETIRED_CONTEXT_KEYS:
                    result[key] = item
                elif not isinstance(item, str) or item not in identifiers:
                    result[key] = AssetRegistry._detach_family(item, identifiers, preserve_operations=preserve_operations)
            return result
        if isinstance(value, list):
            return [AssetRegistry._detach_family(item, identifiers, preserve_operations=preserve_operations) for item in value
                    if not (isinstance(item, str) and item in identifiers)
                    and (not (isinstance(item, dict) and any(item.get(key) in identifiers for key in
                        ("asset_id", "output_asset_id", "person_asset_id", "background_asset_id", "composition_asset_id")
                        if isinstance(item.get(key), str)))
                        or preserve_operations and AssetRegistry._contains_family_operation(item))]
        return value

    @staticmethod
    def _contains_family_operation(value):
        if isinstance(value, dict):
            return AssetRegistry._family_operation_container(value) or any(
                AssetRegistry._contains_family_operation(item) for item in value.values())
        return isinstance(value, list) and any(AssetRegistry._contains_family_operation(item) for item in value)

    @staticmethod
    def _family_operation_container(value):
        """Scheduling siblings share control metadata, not media provenance."""
        if not isinstance(value, dict):
            return False
        if "items" not in value:
            return "cursor" in value and ("request_id" in value or "request_task_ids" in value)
        items = value["items"]
        return ("cursor" in value or "active_task_id" in value or "task_ids" in value or "request_task_ids" in value
            or isinstance(items, list) and isinstance(value.get("status"), str) and any(
                isinstance(item, dict) and "task_id" in item for item in items))

    @staticmethod
    def _family_operation_metadata_error(value):
        items = value.get("items")
        if (not isinstance(items, list) or not isinstance(value.get("id"), str) or not value["id"]
                or not all(isinstance(item, dict) and isinstance(item.get("task_id"), str) and item["task_id"] for item in items)
                or "cursor" in value and (type(value["cursor"]) is not int or not 0 <= value["cursor"] <= len(items))):
            return "OPERATIONAL_QUEUE_METADATA_UNVERIFIED"
        return None

    @staticmethod
    def _family_operation_touches(value, family_ids, deleted_ids, affected_task_ids):
        items = value.get("items")
        return bool(family_ids & deleted_ids) or isinstance(items, list) and any(
            isinstance(item, dict) and isinstance(item.get("task_id"), str)
            and item["task_id"] in affected_task_ids for item in items)

    @staticmethod
    def _context_records(value):
        index = AssetRegistry._family_context_index([{"id": "context", "context": value}], set())
        yield from (record for record, _ in index["records_by_task"]["context"])

    @staticmethod
    def _family_context_index(tasks, relevant_tokens):
        """Visit histories once; scheduling containers never merge sibling media."""
        references, non_operational_references = {}, {}
        families_by_task, records_by_task = {}, {}
        operations_by_task = {}
        for task in tasks:
            matched, non_operational_matched, candidates, operations = set(), set(), [], []

            def visit(value, *, inside_operation=False):
                if isinstance(value, dict):
                    operational = AssetRegistry._family_operation_container(value)
                    candidate = None
                    if isinstance(value.get("id"), str) and not (inside_operation or operational):
                        candidate = [value, None]
                        candidates.append(candidate)
                    operation = None
                    if operational:
                        operation = [value, None]
                        operations.append(operation)
                    raw, owned, children = set(), set(), value.items()
                elif isinstance(value, list):
                    operational, candidate, operation = False, None, None
                    raw, owned, children = set(), set(), ((None, item) for item in value)
                else:
                    if isinstance(value, str) and value in relevant_tokens:
                        matched.add(value)
                        if not inside_operation:
                            non_operational_matched.add(value)
                    return set(), set()
                for key, item in children:
                    if key in RETIRED_CONTEXT_KEYS:
                        continue
                    child_inside = inside_operation or operational
                    if isinstance(item, (dict, list)):
                        child_raw, child_owned = visit(item, inside_operation=child_inside)
                        raw.update(child_raw)
                        if not operational:
                            owned.update(child_owned)
                    elif isinstance(item, str):
                        if key in FAMILY_ASSET_REFERENCE_KEYS:
                            raw.add(item)
                            if not (inside_operation or operational):
                                owned.add(item)
                        if item in relevant_tokens:
                            matched.add(item)
                            if not (inside_operation or operational):
                                non_operational_matched.add(item)
                if candidate is not None:
                    candidate[1] = owned
                if operation is not None:
                    operation[1] = raw
                return raw, owned

            _, families_by_task[task["id"]] = visit(task.get("context", {}))
            records_by_task[task["id"]] = [(record, identifiers) for record, identifiers in candidates if identifiers]
            operations_by_task[task["id"]] = [(record, identifiers) for record, identifiers in operations]
            for token in matched:
                references.setdefault(token, []).append(task["id"])
            for token in non_operational_matched:
                non_operational_references.setdefault(token, []).append(task["id"])
        return {"references": references, "non_operational_references": non_operational_references,
            "families_by_task": families_by_task, "records_by_task": records_by_task,
            "operations_by_task": operations_by_task}

    @staticmethod
    def _detach_family_operations(value, deleted_ids, tokens, affected_task_ids, audit_id):
        """Detach only planned scheduling members; never cancel an unrelated owner."""
        if isinstance(value, dict):
            changed, result = False, {}
            for key, item in value.items():
                if key in RETIRED_CONTEXT_KEYS:
                    result[key] = item
                else:
                    cleaned, modified = AssetRegistry._detach_family_operations(item, deleted_ids, tokens, affected_task_ids, audit_id)
                    result[key], changed = cleaned, changed or modified
            if AssetRegistry._family_operation_container(value):
                items = value.get("items")
                if not isinstance(items, list):
                    return (result, True) if changed else (value, False)
                touches = AssetRegistry._family_operation_touches(value, AssetRegistry._family_ids(value),
                    deleted_ids, affected_task_ids)
                if touches:
                    removed = [(index, item) for index, item in enumerate(items)
                        if item["task_id"] in affected_task_ids or AssetRegistry._family_ids(item) & deleted_ids]
                    positions = {index for index, _ in removed}
                    survivors = [(index, item) for index, item in enumerate(result["items"]) if index not in positions]
                    # Old request IDs stay bound to the original requested task list.
                    if isinstance(value.get("request_id"), str):
                        result.setdefault("request_task_ids", [item["task_id"] for item in items])
                    if isinstance(value.get("completed"), list):
                        result["completed"] = [item for item in result["completed"]
                            if not isinstance(item, dict) or item.get("task_id") not in affected_task_ids]
                    cursor = value.get("cursor")
                    if type(cursor) is int:
                        result["cursor"] = sum(index < cursor for index, _ in survivors)
                    if not survivors:
                        result["status"] = "CANCELLED"
                        result.setdefault("cancelled_at", now())
                    result = {key: AssetRegistry._detach_family(item, tokens, preserve_operations=True)
                        for key, item in result.items() if key != "items" and (not isinstance(item, str) or item not in tokens)}
                    result["items"] = [item for _, item in survivors]
                    result.setdefault("asset_family_deletions", []).append({"audit_id": audit_id,
                        "removed_task_ids": sorted({item["task_id"] for _, item in removed}),
                        "previous_status": value.get("status"), "previous_cursor": cursor,
                        "previous_item_count": len(items), "remaining_item_count": len(survivors)})
                    return result, True
            return (result, True) if changed else (value, False)
        if isinstance(value, list):
            changed, result = False, []
            for item in value:
                cleaned, modified = AssetRegistry._detach_family_operations(item, deleted_ids, tokens, affected_task_ids, audit_id)
                result.append(cleaned)
                changed = changed or modified
            return (result, True) if changed else (value, False)
        return value, False

    @staticmethod
    def _owned_manifest_path(value, root, *, expected=None, within=None):
        if not isinstance(value, (str, Path)) or not str(value):
            raise ValueError("OWNED_MANIFEST_DIRECTORY_UNVERIFIED")
        path = Path(value).absolute()
        resolved = path.resolve()
        if (".." in path.parts or not resolved.is_relative_to(root) or resolved == root
                or (within is not None and (not resolved.is_relative_to(within) or resolved == within))
                or (expected is not None and resolved != Path(expected).resolve())):
            raise ValueError("OWNED_MANIFEST_DIRECTORY_UNVERIFIED")
        for parent in (path, *path.parents):
            if parent.resolve() == root:
                break
            if parent.is_symlink():
                raise ValueError("OWNED_MANIFEST_DIRECTORY_UNVERIFIED")
        return path

    @staticmethod
    def _owned_manifest_directory(asset, manifest, manifest_path, root):
        if asset["type"] not in {"person", "compose"}:
            return None
        schema = manifest.get("schema")
        # ``factory.foreground.repair.v1`` and
        # ``factory.manual-composition.v1`` belonged to the retired
        # Comfy/SAM/manual render family.  Do not recognize their directories
        # as Factory-owned deletion roots: historical records remain readable
        # but can no longer cause a repair/render branch to be selected.
        if schema not in {"factory.foreground.v1", "factory.composition.v1"}:
            return None
        reference = asset.get("legacy_reference", {})
        if schema == "factory.foreground.v1" and not (
            reference.get("jianying_export_import") is True
            or isinstance(reference.get("videofusion_handoff"), dict)
        ):
            return None
        if schema == "factory.composition.v1" and (
            manifest.get("clock_repair") is not None or reference.get("clock_repair_key") is not None
        ):
            return None
        directory = Path(manifest_path).absolute().parent
        resolved = directory.resolve()
        primary = Path(asset.get("external_path") or asset["storage_path"]).resolve()
        fingerprint = manifest.get("input_fingerprint")
        run_id = manifest.get("processing_run_id")
        bound_name = (isinstance(fingerprint, str) and len(fingerprint) == 64
            and all(char in "0123456789abcdef" for char in fingerprint) and directory.name == fingerprint
            and reference.get("input_fingerprint") == fingerprint)
        bound_name = bound_name or bool(run_id and directory.name == run_id and reference.get("processing_run_id") == run_id)
        digest_key = "rgb_sha256" if schema == "factory.foreground.v1" else "output_sha256"
        output_matches = primary.parent == resolved and bool(asset.get("sha256")) and manifest.get(digest_key) == asset["sha256"]
        if (manifest.get("task_id") != asset["task_id"] or asset["task_id"] not in directory.parts
                or not resolved.is_relative_to(root) or resolved == root or not bound_name or not output_matches):
            raise ValueError("OWNED_MANIFEST_DIRECTORY_UNVERIFIED")
        return directory

    def _replaced_external_sources(self, assets, declared_paths, by_file, root):
        """Distinguish overwritten source registrations from the current file owner."""
        replaced = {}
        checked = set()
        boundaries = (self.settings.storage_root.absolute(), self.settings.legacy_tiktok_auto_root.absolute(),
            self.settings.legacy_video_auto_root.absolute(), (Path.home() / "Downloads").absolute(),
            *(candidate.absolute() for candidate in self.settings.readonly_asset_roots))
        for identifier, asset in assets.items():
            if asset.get("type") != "source" or asset.get("registry_status") != "registered":
                continue
            try:
                primary = Path(asset.get("external_path") or asset["storage_path"]).absolute()
                canonical = str(primary.resolve())
                if (canonical in checked or primary.resolve().is_relative_to(root)
                        or primary not in declared_paths.get(identifier, set()) or not primary.is_file()
                        or any(path.is_symlink() for path in (primary, *primary.parents)
                            if any(path.is_relative_to(boundary) for boundary in boundaries))):
                    continue
                checked.add(canonical)
                stat = primary.stat()
                inode_key = ("inode", stat.st_dev, stat.st_ino)
                owners = by_file.get(("path", canonical), set()) | by_file.get(inode_key, set())
                stale, current = [], set()
                for owner in sorted(owners):
                    row = assets[owner]
                    digest = row.get("sha256")
                    if (row.get("type") != "source" or row.get("registry_status") != "registered"
                            or Path(row.get("external_path") or row["storage_path"]).absolute() != primary
                            or not isinstance(digest, str) or len(digest) != 64
                            or any(char not in "0123456789abcdef" for char in digest)):
                        break
                    error = self._family_external_file_error(row, primary)
                    if error == "MEDIA_IDENTITY_MISMATCH":
                        stale.append({"asset_id": owner, "sha256": digest})
                    elif error is None:
                        current.add(owner)
                    else:
                        break
                else:
                    if stale:
                        actual = file_hash(primary)
                        if all(assets[owner]["sha256"] == actual for owner in current) and all(row["sha256"] != actual for row in stale):
                            replaced[canonical] = {"actual_sha256": actual, "stale": stale, "current": current, "inode_key": inode_key}
            except (OSError, ValueError, TypeError, KeyError):
                # Ordinary file protections apply if the replacement cannot be verified.
                continue
        return replaced

    @staticmethod
    def _preserved_identity_mismatch_files(files):
        rows = []
        for item in files:
            if item["action"] != "KEEP_IDENTITY_MISMATCH_FILE":
                continue
            path = Path(item["path"])
            try:
                preserved = path.is_file() and not path.is_symlink() and file_hash(path) == item["actual_sha256"]
            except OSError:
                preserved = False
            rows.append({"path": item["path"], "actual_sha256": item["actual_sha256"], "preserved": preserved})
        return rows

    def _family_plan(self, requested, scope, state, session):
        requested = sorted(set(requested))
        if scope == "production" and self.repository.app_mode == "integration":
            production_task_ids = {task["id"] for task in state["tasks"] if task["execution_mode"] == "integration"}
            visible_asset_ids = {asset["id"] for asset in state["assets"] if asset["task_id"] in production_task_ids
                and asset["registry_status"] != "mock"}
        else:
            visible_asset_ids = {asset["id"] for asset in state["assets"]}
        if not requested or any(identifier not in visible_asset_ids for identifier in requested):
            raise HTTPException(404, "所选素材不存在或不属于当前素材视图")
        assets = {row["id"]: row for row in state["assets"]}
        identities = list(session.scalars(select(m.AssetIdentity)))
        for identity in identities:
            old = identity.deletion_snapshot.get("asset", {})
            if identity.id not in assets and old.get("id") == identity.id:
                assets[identity.id] = {**old, "registry_status": "deleted"}
        paths, declared_paths, path_errors, edges, external = {}, {}, {}, set(), []
        owned_directories, asset_directories, directory_errors = {}, {}, {}
        root = self.settings.storage_root.resolve()
        diagnostic_preview_index = self._diagnostic_preview_file_index(assets.keys())
        for identifier, asset in assets.items():
            try:
                paths[identifier] = set() if asset["type"] == "source_candidate" or asset["registry_status"] == "mock" else self._asset_files(asset,
                    diagnostic_preview_index=diagnostic_preview_index)
                if asset["type"] == "source_candidate":
                    values = [asset.get("storage_path"), asset.get("legacy_reference", {}).get("raw_result_path"),
                        asset.get("legacy_reference", {}).get("analysis_report")]
                    paths[identifier] = {Path(value).absolute() for value in values if value and Path(value).resolve().is_relative_to(root)}
                declared_paths[identifier] = set(paths[identifier])
                parents = self._family_ids(asset.get("legacy_reference", {}))
                source_bindings = [asset.get("legacy_reference", {})]
                manifest_path = asset.get("legacy_reference", {}).get("manifest_path")
                if manifest_path and Path(manifest_path).is_file():
                    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
                    source_bindings.append(manifest)
                    parents.update(self._family_ids(manifest))
                    try:
                        directory = self._owned_manifest_directory(asset, manifest, manifest_path, root)
                    except ValueError:
                        directory_errors[identifier] = str(Path(manifest_path).absolute().parent)
                        directory = None
                    if directory is not None:
                        asset_directories[identifier] = directory
                        if directory not in owned_directories:
                            owned_directories[directory] = {path.absolute() for path in directory.rglob("*") if path.is_file() or path.is_symlink()}
                        paths[identifier].update(owned_directories[directory])
                for binding in source_bindings:
                    source_path, source_sha256 = binding.get("source_path"), binding.get("source_sha256")
                    if source_path and source_sha256:
                        parents.update(candidate["id"] for candidate in assets.values()
                            if candidate["type"] == "source" and candidate.get("sha256") == source_sha256
                            and candidate.get("external_path") and Path(candidate["external_path"]).resolve() == Path(source_path).resolve())
                for parent in parents & assets.keys():
                    if parent != identifier:
                        edges.add((parent, identifier, "EXPLICIT_ASSET_LINK"))
            except (OSError, ValueError, TypeError, KeyError):
                paths[identifier] = set()
                declared_paths[identifier] = set()
                path_errors[identifier] = "FILE_PLAN_UNVERIFIED"
        relevant_tokens = assets.keys() | {str(path) for asset_paths in declared_paths.values() for path in asset_paths}
        context_index = self._family_context_index(state["tasks"], relevant_tokens)
        by_file = {}
        for identifier, asset_paths in paths.items():
            for path in asset_paths:
                # Identical content is not a relationship; only an actual shared path/inode is.
                canonical = ("path", str(path.resolve()))
                owners = by_file.setdefault(canonical, set())
                owners.add(identifier)
                if path.is_file() and not path.is_symlink():
                    stat = path.stat()
                    by_file.setdefault(("inode", stat.st_dev, stat.st_ino), set()).add(identifier)
        replaced_sources = self._replaced_external_sources(assets, declared_paths, by_file, root)
        replaced_by_file = {key: proof for path, proof in replaced_sources.items()
            for key in (("path", path), proof["inode_key"])}
        for file_key, owners in by_file.items():
            proof = replaced_by_file.get(file_key)
            # Sharing a mutable download path does not make an overwritten
            # registration part of the verified current video's family.
            current = proof["current"] & owners if proof else set()
            for group in (owners - current, current):
                ordered = sorted(group)
                for identifier in ordered[1:]:
                    edges.add((ordered[0], identifier, "SHARED_PHYSICAL_FILE"))
        for composition in session.scalars(select(m.CompositionAsset)):
            if composition.asset_id not in assets:
                continue
            for parent in [composition.person_asset_id,
                    session.get(m.BackgroundAsset, composition.background_id).asset_id if composition.background_id and session.get(m.BackgroundAsset, composition.background_id) else None]:
                if parent in assets and parent != composition.asset_id:
                    edges.add((parent, composition.asset_id, "TYPED_COMPOSITION_LINK"))
            source = session.get(m.SourceVideo, composition.source_video_id) if composition.source_video_id else None
            if source and source.external_path:
                for identifier, asset in assets.items():
                    if asset["type"] != "source" or asset.get("external_path") != source.external_path:
                        continue
                    if str(Path(source.external_path).resolve()) in replaced_sources and source.sha256 != asset.get("sha256"):
                        continue
                    edges.add((identifier, composition.asset_id, "TYPED_SOURCE_FILE_LINK"))
        for task in state["tasks"]:
            for record, record_family_ids in context_index["records_by_task"][task["id"]]:
                identifiers = sorted(record_family_ids & assets.keys())
                for identifier in identifiers[1:]:
                    edges.add((identifiers[0], identifier, "EXPLICIT_VERSION_RECORD"))
        selected = set(requested)
        changed = True
        while changed:
            changed = False
            for left, right, reason in sorted(edges):
                if (left in selected) == (right in selected):
                    continue
                candidate = right if left in selected else left
                asset = assets[candidate]
                selected.add(candidate)
                changed = True
        selected_ids = sorted(selected)
        selected_task_ids = {assets[identifier]["task_id"] for identifier in selected_ids}
        affected_task_ids = selected_task_ids | {task["id"] for task in state["tasks"]
            if context_index["families_by_task"][task["id"]] & selected}
        orphan_outputs, orphan_errors = [], []
        selected_sources = [assets[identifier] for identifier in selected_ids if assets[identifier]["type"] == "source"]
        records, run_ids = [], set()
        snapshots = {}

        def add_record(row, action="DELETE", reason="EXACT_ASSET_OWNERSHIP"):
            identifier = getattr(row, "id", None) or row.resource_key
            key = (row.__tablename__, identifier)
            if key in snapshots:
                return
            snapshots[key] = self._record_snapshot(row)
            records.append({"table": row.__tablename__, "id": identifier, "action": action, "reason": reason})

        for identifier in selected_ids:
            run_id = assets[identifier].get("legacy_reference", {}).get("processing_run_id")
            if run_id:
                run_ids.add(run_id)
        run_ids.update(row["processing_run_id"] for row in orphan_outputs)
        shared_source_paths = set()
        source_hashes_by_path = {}
        for source_asset in selected_sources:
            source_path = source_asset.get("external_path") or source_asset.get("storage_path")
            source_hashes_by_path.setdefault(source_path, set()).add(source_asset.get("sha256"))
        for source in session.scalars(select(m.SourceVideo)):
            if not source.external_path or source.external_path not in source_hashes_by_path:
                continue
            canonical = Path(source.external_path).resolve()
            proof = replaced_sources.get(str(canonical))
            other_task = session.scalar(select(m.Task.id).where(m.Task.source_video_id == source.id, m.Task.id.not_in(sorted(selected_task_ids))).limit(1))
            if other_task and (not proof or source.sha256 in {None, proof["actual_sha256"]}):
                shared_source_paths.add(canonical)
                add_record(source, "KEEP_SHARED", "SOURCE_STILL_OWNED_BY_UNSELECTED_TASK")
            elif not other_task and (not proof or source.sha256 in source_hashes_by_path[source.external_path]):
                add_record(source)
        context_records, context_record_family_ids = [], {}
        for task in state["tasks"]:
            for record, record_family_ids in context_index["records_by_task"][task["id"]]:
                if record_family_ids & selected:
                    key = ("task_context", task["id"] + ":" + record["id"])
                    snapshots[key] = record
                    records.append({"table": key[0], "id": key[1], "action": "DELETE", "reason": "EXACT_VERSION_INTERVENTION_OR_REPAIR"})
                    context_records.append(record)
                    context_record_family_ids[id(record)] = record_family_ids
                    if record.get("run_id"):
                        run_ids.add(record["run_id"])
        operation_protections, operation_owner_ids = [], set()
        for task in state["tasks"]:
            for position, (record, record_family_ids) in enumerate(context_index["operations_by_task"][task["id"]]):
                error = self._family_operation_metadata_error(record)
                declared_tasks = record.get("task_ids")
                malformed_touch = error is not None and (
                    isinstance(record.get("active_task_id"), str) and record["active_task_id"] in affected_task_ids
                    or isinstance(declared_tasks, list) and any(isinstance(item, str) and item in affected_task_ids for item in declared_tasks))
                if not malformed_touch and not self._family_operation_touches(record, record_family_ids, selected, affected_task_ids):
                    continue
                name = record.get("id") if isinstance(record.get("id"), str) else "unidentified-operation-" + str(position)
                key = ("task_context", f"{task['id']}:operation:{position}:{name}")
                operation_owner_ids.add(task["id"])
                snapshots[key] = record
                records.append({"table": key[0], "id": key[1], "action": "DETACH", "reason": "OPERATIONAL_MEMBER_REFERENCES"})
                status = str(record.get("status", "")).upper()
                if error is None and status in {"ACTIVE", "PAUSED", "RUNNING", "QUEUED"}:
                    error = "OPERATIONAL_QUEUE_IN_USE"
                elif error is None and status not in {"COMPLETED", "COMPLETED_WITH_ERRORS", "CANCELLED", "CANCELED", "FAILED", "SKIPPED"}:
                    error = "OPERATIONAL_QUEUE_METADATA_UNVERIFIED"
                if error:
                    operation_protections.append({"type": "task_context", "id": key[1], "reason": error})
        for model in (m.Review, m.QualityAssessment, m.CutoutAsset, m.CompositionAsset, m.BackgroundAsset):
            for row in session.scalars(select(model)):
                if row.asset_id in selected:
                    add_record(row)
                    if isinstance(row, m.QualityAssessment):
                        run_ids.add(row.processing_run_id)
                elif isinstance(row, m.CompositionAsset) and row.person_asset_id in selected:
                    # Closure must include all typed descendants, even if a registry row was removed earlier.
                    add_record(row)
        referenced_workflows = {snapshot["workflow_id"] for (table, _), snapshot in snapshots.items() if table == "cutout_assets"}
        for workflow in session.scalars(select(m.WorkflowSnapshot)):
            if workflow.id in referenced_workflows or workflow.processing_run_id in run_ids:
                other = session.scalar(select(m.CutoutAsset.id).where(m.CutoutAsset.workflow_id == workflow.id, m.CutoutAsset.asset_id.not_in(selected_ids)).limit(1))
                if not other:
                    add_record(workflow)
        published_anchor_ids = set()
        active_publications = []
        for publication in session.scalars(select(m.PublishingTask)):
            if publication.video_id not in selected:
                continue
            has_receipt = publication.submission_state in {"SUBMITTED", "SUBMITTING", "UNKNOWN_EXTERNAL_RESULT", "PUBLISHED_VERIFIED"} or bool(publication.platform_video_id or publication.platform_url)
            active = session.scalar(select(m.PublishRun.id).where(m.PublishRun.publishing_task_id == publication.id,
                m.PublishRun.status.in_(["QUEUED", "RUNNING", "SUBMITTING"])).limit(1))
            if has_receipt or active:
                if active:
                    active_publications.append(active)
                published_anchor_ids.add(publication.video_id)
                add_record(publication, "KEEP_RECEIPT", "PUBLICATION_RECEIPT_OR_UNKNOWN_EXTERNAL_RESULT")
                continue
            for model in (m.StepExecution, m.ResourceLock, m.DescriptionUsage, m.PublishRun):
                for row in session.scalars(select(model).where(model.publishing_task_id == publication.id)):
                    add_record(row)
            add_record(publication)
        for run in session.scalars(select(m.ProcessingRun)):
            if run.id not in run_ids:
                continue
            outputs = {identifier for identifier, asset in assets.items() if asset.get("legacy_reference", {}).get("processing_run_id") == run.id}
            outputs.update(row.asset_id for row in session.scalars(select(m.QualityAssessment).where(m.QualityAssessment.processing_run_id == run.id)))
            outputs.update(identifier for record in context_records if record.get("run_id") == run.id
                for identifier in context_record_family_ids[id(record)] & assets.keys())
            outputs.update(row["source_asset_id"] for row in orphan_outputs if row["processing_run_id"] == run.id)
            paid_unknown = "UNKNOWN_EXTERNAL" in (run.error_code or "") or self._contains_identifier(run.resource_info, "UNKNOWN_EXTERNAL_REQUEST")
            prompts = list(session.scalars(select(m.Prompt.id).where(m.Prompt.processing_run_id == run.id)))
            action = "DELETE" if outputs and outputs <= selected and not paid_unknown and not prompts else "DETACH"
            add_record(run, action, "EXCLUSIVE_FINISHED_OUTPUTS" if action == "DELETE" else "OTHER_OUTPUT_OR_EXTERNAL_REQUEST_HISTORY")
        for error in session.scalars(select(m.ErrorLog)):
            if self._family_ids(error.details) & selected or any(self._contains_identifier(error.details, identifier) for identifier in run_ids):
                add_record(error)
        for identifier in selected_ids:
            row = session.get(m.VideoAsset, identifier)
            if row:
                add_record(row)
            identity = session.get(m.AssetIdentity, identifier)
            if identity:
                add_record(identity, "KEEP_RECEIPT_ANCHOR" if identifier in published_anchor_ids else "DELETE",
                    "PUBLISHED_FOREIGN_KEY_REQUIRES_ANCHOR" if identifier in published_anchor_ids else "FAMILY_IDENTITY")
        reasons, warnings, references, files = (["RUNNING"] if active_publications else []), [], [], {}
        reasons.extend(row["reason"] for row in operation_protections)
        references.extend(operation_protections)
        if orphan_errors:
            reasons.append("ORPHAN_OUTPUT_IDENTITY_UNVERIFIED")
            references.extend({"type": "path", "id": path, "reason": "ORPHAN_OUTPUT_IDENTITY_UNVERIFIED"} for path in orphan_errors)
        references.extend({"type": "publish_run", "id": identifier, "reason": "RUNNING"} for identifier in active_publications)
        from app.integrations.retired_background_receipts import capture_background_receipts

        retired_background_receipts = []
        tasks_by_id = {task["id"]: task for task in state["tasks"]}
        for task_id in sorted(affected_task_ids):
            try:
                retired_background_receipts.extend(capture_background_receipts(state, tasks_by_id[task_id], root))
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                reasons.append("RPA_RECEIPT_PROOF_UNVERIFIED")
                references.append({"type": "task", "id": task_id, "reason": "RPA_RECEIPT_PROOF_UNVERIFIED"})
        stale_source_files = {}
        for path, proof in replaced_sources.items():
            stale = [row for row in proof["stale"] if row["asset_id"] in selected]
            if not stale:
                continue
            if proof["current"] and proof["current"] <= selected and Path(path) not in shared_source_paths:
                # The matching registrations supply the file entry. Stale
                # registrations only supply their own record and descendants.
                for row in stale:
                    identifier = row["asset_id"]
                    declared_paths[identifier] = {value for value in declared_paths[identifier] if str(value.resolve()) != path}
            else:
                stale_source_files[path] = {"actual_sha256": proof["actual_sha256"],
                    "recorded_sha256s": sorted({row["sha256"] for row in stale}), "recorded_asset_sha256s": stale}
        for identifier in selected_ids:
            asset = assets[identifier]
            plan = self._deletion_plan(asset, state, session, check_writers=False,
                file_paths=declared_paths, path_owners=by_file, path_errors=path_errors, family=True,
                stale_source_files=stale_source_files, context_task_references=context_index["non_operational_references"])
            reasons.extend(plan["reasons"])
            warnings.extend(plan["warnings"])
            references.extend({**item, "asset_id": identifier} for item in plan["references"])
            if identifier in path_errors:
                reasons.append(path_errors[identifier])
            if identifier in directory_errors:
                reasons.append("FILE_PLAN_UNVERIFIED")
                references.append({"type": "path", "id": directory_errors[identifier], "reason": "OWNED_MANIFEST_DIRECTORY_UNVERIFIED", "asset_id": identifier})
            for item in plan["files"]:
                path = Path(item["path"])
                canonical = path.resolve()
                owners = by_file.get(("path", str(canonical)), set())
                proof = replaced_sources.get(str(canonical))
                live_owners = proof["current"] if proof else owners
                product_shared = any(product.get("image") and Path(product["image"]).is_absolute() and Path(product["image"]).resolve() == canonical for product in state["products"])
                keep = bool(live_owners - selected) or product_shared or canonical in shared_source_paths
                action = "KEEP_IDENTITY_MISMATCH_FILE" if item["action"] == "KEEP_IDENTITY_MISMATCH_FILE" else "KEEP_SHARED" if keep else "DELETE"
                files[str(path)] = {**item, "asset_ids": sorted(owners), "shared": keep, "action": action}
                if not path.resolve().is_relative_to(root):
                    files[str(path)]["external_registered_media"] = True
                    if path == Path(asset.get("external_path") or asset.get("storage_path")).absolute():
                        files[str(path)]["sha256"] = asset.get("sha256")
        directories = {asset_directories[identifier] for identifier in selected_ids if identifier in asset_directories}
        directories.update(Path(row["directory"]) for row in orphan_outputs)
        affected_task_ids.update(row["task_id"] for row in orphan_outputs)
        for row in records:
            if row["table"] == "processing_runs" and row["action"] == "DELETE":
                run = snapshots[(row["table"], row["id"])]
                for log_key in ("stdout_log_path", "stderr_log_path"):
                    if run.get(log_key):
                        path = Path(run[log_key]).absolute()
                        directory = path.parent.parent if path.parent.name == "logs" else path.parent
                        if row["id"] in directory.parts and directory.resolve().is_relative_to(root):
                            directories.add(directory)
        for record in context_records:
            if record.get("directory") and record["id"] in Path(record["directory"]).parts:
                directory = Path(record["directory"]).absolute()
                if directory.resolve().is_relative_to(root):
                    directories.add(directory)
        listed_paths = {Path(value).resolve() for value in files}
        for directory in sorted(directories):
            if any(parent.is_symlink() for parent in [directory, *directory.parents] if parent.is_relative_to(root)):
                reasons.append("SYMLINK_FILE_PROTECTED")
                continue
            for child in directory.rglob("*"):
                if child.is_symlink():
                    reasons.append("SYMLINK_FILE_PROTECTED")
                    continue
                if not child.is_file() or child.resolve() in listed_paths:
                    continue
                stat = child.stat()
                owners = by_file.get(("path", str(child.resolve())), set())
                keep = bool(owners - selected)
                files[str(child.absolute())] = {"path": str(child.absolute()), "exists": True, "size": stat.st_size,
                    "mtime_ns": stat.st_mtime_ns, "allocated_bytes": stat.st_blocks * 512, "link_count": stat.st_nlink,
                    "asset_ids": sorted(owners), "shared": keep, "action": "KEEP_SHARED" if keep else "DELETE"}
                listed_paths.add(child.resolve())
        receipt_paths = {Path(ticket[key]).resolve() for group in retired_background_receipts
            for ticket in group["tickets"] for key in ("ticket_path", "request_path", "response_path")}
        receipt_paths.update(Path(claim["path"]).resolve() for group in retired_background_receipts
            for ticket in group["tickets"] for claim in ticket["claims"])
        for item in files.values():
            if receipt_paths and Path(item["path"]).resolve() in receipt_paths:
                item.update(action="KEEP_SHARED", shared=True)
        files = [files[key] for key in sorted(files)]
        external.extend({"asset_id": registration["asset_id"], "path": row["path"], "reason": "KEEP_IDENTITY_MISMATCH_FILE"}
            for row in files if row["action"] == "KEEP_IDENTITY_MISMATCH_FILE"
            for registration in row["recorded_asset_sha256s"])
        for run in state["runs"]:
            if run["id"] in run_ids and run["status"].lower() in {"queued", "running", "verifying"}:
                reasons.append("RUNNING")
        if not reasons:
            try:
                writers = self._file_writers([Path(row["path"]) for row in files if row["exists"] and row["action"] == "DELETE"])
                if writers:
                    reasons.append("FILE_IN_USE")
                    references.extend({"type": "process", "id": pid, "reason": "FILE_IN_USE"} for pid in writers)
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                reasons.append("WINDOWS_WRITER_PROBE_NOT_AVAILABLE" if str(exc) == "WINDOWS_WRITER_PROBE_NOT_AVAILABLE" else "FILE_LOCK_CHECK_FAILED")
        counts = {}
        for row in records:
            key = row["table"] + ":" + row["action"]
            counts[key] = counts.get(key, 0) + 1
        plan = {"requested_asset_ids": requested, "expanded_asset_ids": selected_ids,
            "assets": [{**assets[identifier], "delete_protection": [row["reason"] for row in references if row.get("asset_id") == identifier and row["reason"] in reasons]} for identifier in selected_ids],
            "edges": [{"from_asset_id": left, "to_asset_id": right, "reason": reason} for left, right, reason in sorted(edges) if left in selected or right in selected],
            "references": references, "records": records, "record_actions": counts, "files": files, "file_count": sum(row["exists"] and row["action"] == "DELETE" for row in files),
            "affected_task_ids": sorted(affected_task_ids), "remaining_external_media": list({(row["asset_id"], row["path"]): row for row in external}.values()),
            "can_delete": not reasons, "reasons": sorted(set(reasons)), "warnings": sorted(set(warnings)),
            "requires_impact_confirmation": True, "bytes_to_release": sum(row["size"] for row in files if row["action"] == "DELETE"),
            "allocated_bytes_reclaim_estimate": sum(row["allocated_bytes"] for row in files if row["link_count"] == 1 and row["action"] == "DELETE"),
            "retained_shared_bytes": sum(row["size"] for row in files if row["action"] == "KEEP_SHARED"),
            "retained_identity_mismatch_bytes": sum(row["size"] for row in files if row["action"] == "KEEP_IDENTITY_MISMATCH_FILE"),
            "status": reasons[0] if reasons else "FAMILY_CONFIRMATION_REQUIRED", "published_anchor_ids": sorted(published_anchor_ids),
            "orphan_outputs": orphan_outputs, "retired_background_receipts": retired_background_receipts}
        plan["fingerprint"] = hashlib.sha256(json.dumps({"plan": plan, "snapshots": {table+":"+identifier: snapshot for (table, identifier), snapshot in snapshots.items()},
            "task_contexts": {row["id"]: row["context"] for row in state["tasks"] if row["id"] in affected_task_ids}}, sort_keys=True).encode()).hexdigest()
        plan["_snapshots"] = snapshots
        plan["_operation_owner_ids"] = operation_owner_ids
        return plan

    def family_deletion_plan(self, asset_ids, *, scope="production"):
        # Planning only reads committed metadata and files. Keep a consistent
        # database snapshot without freezing unrelated production/UI behind the
        # global write locks. Execution still reacquires both locks and rebuilds
        # the full plan, including fingerprints, ownership and writer checks.
        with Session(self.repository.engine) as session:
            if self.repository.engine.dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN")
            plan = self._family_plan(asset_ids, scope, self.repository._read(session), session)
            return {key: value for key, value in plan.items() if not key.startswith("_")}

    def delete_family(self, asset_ids, fingerprint, *, scope="production", confirmed=False, impact_confirmed=False):
        moved, audit_id = [], new_id("audit")
        quarantine = self.settings.storage_root / ".asset-delete" / audit_id
        manifest = quarantine / "deletion.json"
        journal_dir_created = False
        try:
            if not confirmed or not impact_confirmed:
                raise HTTPException(422, {"code": "DELETE_FAMILY_CONFIRMATION_REQUIRED", "message": "请确认删除整个关联家族、所列历史记录及确切媒体路径；包括计划内登记的 Legacy 原片，未列文件不删除"})
            root = self.settings.storage_root.resolve()
            if (not quarantine.resolve().is_relative_to(root)
                    or any(path.is_symlink() for path in [quarantine, *quarantine.parents] if path.is_relative_to(self.settings.storage_root.absolute()))):
                raise HTTPException(409, {"code": "SYMLINK_FILE_PROTECTED", "message": "删除暂存路径不在 Factory 的安全存储范围"})
            with self.alpha_preview_lock, self.repository.lock, Session(self.repository.engine) as session:
                state = self.repository._read(session)
                plan = self._family_plan(asset_ids, scope, state, session)
                if not plan["can_delete"]:
                    raise HTTPException(409, {"code": plan["status"], "message": "运行或路径保护未通过，整个家族均未删除", "reasons": plan["reasons"], "references": plan["references"]})
                if fingerprint != plan["fingerprint"]:
                    raise HTTPException(409, {"code": "DELETE_PLAN_CHANGED", "message": "家族、文件或历史引用已变化，请重新检查并确认"})
                disk_free_before = shutil.disk_usage(self.settings.storage_root).free
                try:
                    staging_moves = [(Path(item["path"]), quarantine / str(index))
                        for index, item in enumerate(plan["files"]) if item["exists"] and item["action"] == "DELETE"]
                    if staging_moves:
                        # Declare the entire confirmed intent durably before the
                        # first move. Recovery checks target existence; a declared
                        # move alone does not mean it happened. Rewriting every
                        # growing prefix made large deletions quadratic in I/O.
                        quarantine.mkdir(parents=True, exist_ok=False)
                        journal_dir_created = True
                        with manifest.open("x", encoding="utf-8") as journal:
                            json.dump({"audit_id": audit_id, "asset_ids": plan["expanded_asset_ids"], "state": "STAGING",
                                "moves_are": "DECLARED_CHECK_TARGET_EXISTENCE",
                                "moves": [{"source": str(source), "target": str(target)} for source, target in staging_moves]}, journal)
                            journal.flush()
                            os.fsync(journal.fileno())
                    for source, target in staging_moves:
                        os.replace(source, target)
                        moved.append((source, target))
                    deleted_ids = set(plan["expanded_asset_ids"])
                    deleted_paths = {row["path"] for row in plan["files"] if row["action"] == "DELETE"}
                    deleted_records = {row["id"] for row in plan["records"] if row["action"] == "DELETE"}
                    tokens = deleted_ids | deleted_paths | deleted_records
                    source_ids = {row["id"] for row in plan["records"] if row["table"] == "source_videos" and row["action"] == "DELETE"}
                    for task in session.scalars(select(m.Task).where(m.Task.source_video_id.in_(sorted(source_ids)))):
                        task.source_video_id = None
                    session.flush()
                    ordered = (m.StepExecution, m.ResourceLock, m.DescriptionUsage, m.PublishRun, m.PublishingTask,
                        m.Review, m.QualityAssessment, m.CompositionAsset, m.CutoutAsset, m.BackgroundAsset,
                        m.WorkflowSnapshot, m.ProcessingRun, m.ErrorLog, m.SourceVideo, m.VideoAsset, m.AssetIdentity)
                    for model in ordered:
                        for item in [row for row in plan["records"] if row["table"] == model.__tablename__]:
                            row = session.get(model, item["id"])
                            if not row:
                                continue
                            if item["action"] == "DELETE":
                                session.delete(row)
                            elif isinstance(row, m.ProcessingRun):
                                row.resource_info = self._detach_family(row.resource_info, tokens)
                                row.logs = self._detach_family(row.logs, tokens)
                            elif isinstance(row, m.AssetIdentity):
                                row.deleted_at = datetime.fromisoformat(now())
                                row.deletion_snapshot = {"status": "PARTIAL_RECEIPT_ANCHOR_RETAINED", "family_delete_audit_id": audit_id}
                        session.flush()
                    affected_task_ids = set(plan["affected_task_ids"])
                    for task in session.scalars(select(m.Task)):
                        affected = task.id in affected_task_ids
                        cleaned, operations_changed = task.context, False
                        if task.id in plan["_operation_owner_ids"]:
                            cleaned, operations_changed = self._detach_family_operations(task.context, deleted_ids,
                                tokens, affected_task_ids, audit_id)
                        if not affected:
                            if operations_changed:
                                task.context = cleaned
                            continue
                        context = self._detach_family(cleaned, tokens, preserve_operations=True)
                        task.collector_result = self._detach_family(task.collector_result, tokens)
                        context.setdefault("asset_family_deletions", []).append({"audit_id": audit_id, "asset_ids": plan["expanded_asset_ids"], "deleted_at": now()})
                        production = context.setdefault("production", {})
                        production.update(automatic=False, review_approved=False,
                            asset_family_deleted={"status": "INVALIDATED", "audit_id": audit_id, "asset_ids": plan["expanded_asset_ids"], "saved_at": now()})
                        production.pop("deferred_continue", None)
                        task.context = context
                        if task.status != "QUARANTINED":
                            task.status = "CANCELLED"
                        task.updated_at = datetime.fromisoformat(now())
                    for batch in session.scalars(select(m.ProductionBatch)):
                        if any(item.get("task_id") in plan["affected_task_ids"] for item in batch.items):
                            batch.items = [{**item, "status": "CANCELLED", "error_code": "ASSET_FAMILY_DELETED", "family_delete_audit_id": audit_id}
                                if item.get("task_id") in plan["affected_task_ids"] else item for item in batch.items]
                    session.add(m.AuditLog(id=audit_id, task_id=plan["affected_task_ids"][0], action="asset.family_delete", entity_id=plan["requested_asset_ids"][0],
                        message=json.dumps({**{key: value for key, value in plan.items() if not key.startswith("_")},
                            "record_snapshots": {table+":"+identifier: snapshot for (table, identifier), snapshot in plan["_snapshots"].items()},
                            "status": "CLEANUP_PENDING", "disk_free_before": disk_free_before}, ensure_ascii=False), created_at=datetime.fromisoformat(now())))
                    if not all(row["preserved"] for row in self._preserved_identity_mismatch_files(plan["files"])):
                        raise ValueError("RETAINED_EXTERNAL_MEDIA_IDENTITY_CHANGED")
                    from app.integrations.retired_background_receipts import RETIREMENT_ACTION, verify_receipt_groups

                    receipt_groups_by_task = {}
                    for group in verify_receipt_groups(plan["retired_background_receipts"], root):
                        receipt_groups_by_task.setdefault(group["task_id"], []).append(group)
                    for task_id, groups in receipt_groups_by_task.items():
                        session.add(m.AuditLog(id=new_id("audit"), task_id=task_id, action=RETIREMENT_ACTION,
                            entity_id=audit_id, message=json.dumps({"groups": groups}), created_at=datetime.fromisoformat(now())))
                    session.commit()
                except Exception as exc:
                    session.rollback()
                    restore_errors = []
                    for source, target in reversed(moved):
                        try:
                            if target.exists():
                                os.replace(target, source)
                        except OSError as restore_error:
                            restore_errors.append({"path": str(source), "quarantined_path": str(target), "error": str(restore_error)})
                    if not restore_errors and journal_dir_created:
                        manifest.unlink(missing_ok=True)
                        if quarantine.exists():
                            quarantine.rmdir()
                    raise HTTPException(500, {"code": "ASSET_FAMILY_DELETE_FAILED", "message": f"家族删除未完成，数据库记录保留：{type(exc).__name__}",
                        "restore_errors": restore_errors, "recovery_manifest": str(manifest) if restore_errors else None}) from None
        except HTTPException as exc:
            for identifier in set(asset_ids):
                self._record_deletion_failure(identifier, exc.detail)
            raise
        released, allocated, errors = 0, 0, []
        for source, target in moved:
            try:
                stat = target.stat()
                target.unlink()
                released += stat.st_size
                if stat.st_nlink == 1:
                    allocated += stat.st_blocks * 512
            except OSError as exc:
                errors.append({"path": str(target), "error": exc.strerror or str(exc)})
        if journal_dir_created and quarantine.exists() and not errors:
            manifest.unlink(missing_ok=True)
            quarantine.rmdir()
        preserved_mismatch = self._preserved_identity_mismatch_files(plan["files"])
        errors.extend({"path": row["path"], "error": "RETAINED_EXTERNAL_MEDIA_IDENTITY_CHANGED"}
            for row in preserved_mismatch if not row["preserved"])
        result = {"status": "DELETED_WITH_CLEANUP_ERROR" if errors else "PARTIAL" if plan["published_anchor_ids"] else "DELETED",
            "record_deleted": True, "deleted_asset_ids": plan["expanded_asset_ids"], "affected_asset_ids": plan["expanded_asset_ids"],
            "affected_task_ids": plan["affected_task_ids"], "released_bytes": released, "deleted_allocated_bytes": allocated,
            "retained_shared_bytes": plan["retained_shared_bytes"], "cleanup_errors": errors, "audit_id": audit_id,
            "retained_identity_mismatch_bytes": plan["retained_identity_mismatch_bytes"],
            "preserved_identity_mismatch_files": preserved_mismatch,
            "identity_mismatch_files_preserved": all(row["preserved"] for row in preserved_mismatch),
            "record_actions": plan["record_actions"], "published_anchor_ids": plan["published_anchor_ids"],
            "original_files_absent": all(not Path(row["path"]).exists() for row in plan["files"] if row["action"] == "DELETE"),
            "shared_files_preserved": all(Path(row["path"]).is_file() for row in plan["files"] if row["exists"] and row["action"] == "KEEP_SHARED"),
            "disk_free_before": disk_free_before, "disk_free_after": shutil.disk_usage(self.settings.storage_root).free}
        with self.repository.lock, Session(self.repository.engine) as session:
            audit = session.get(m.AuditLog, audit_id)
            audit.message = json.dumps({**json.loads(audit.message), "result": result, "status": result["status"]}, ensure_ascii=False)
            session.commit()
        return result

    def media_status(self, asset):
        result = {"asset_id": asset["id"], "available": False, "preview_available": False,
                  "status": "NOT_REGISTERED", "exists": False, "path": asset.get("external_path") or asset["storage_path"],
                  "size": None, "recorded_size": asset.get("size"), "hash_check": "NOT_RECHECKED"}
        if asset.get("status") == "MEDIA_DELETED":
            return {**result, "status": "MEDIA_DELETED", "size": 0, "deletion": asset.get("legacy_reference", {}).get("media_deletion")}
        if asset["type"] == "source_candidate":
            return {**result, "status": "SOURCE_CANDIDATE"}
        if asset["registry_status"] != "registered":
            return result
        try:
            path = self.read_path(result["path"])
            result["path"] = str(path)
            result["exists"] = path.is_file()
            if not result["exists"]:
                return {**result, "status": "OUTPUT_NOT_FOUND"}
            result["size"] = path.stat().st_size
            if not result["size"] or result["size"] != asset.get("size"):
                return {**result, "status": "SIZE_MISMATCH"}
            result.update(available=True, status="FILE_PRESENT", preview_available=True)
            if asset["type"] == "person":
                reference = asset["legacy_reference"]
                alpha = self.read_path(reference["alpha_path"])
                result["alpha"] = {"path": str(alpha), "exists": alpha.is_file(),
                                   "sha256": reference.get("alpha_sha256"), "hash_check": "NOT_RECHECKED"}
                preview = self.read_path(reference["preview_path"])
                result["preview_available"] = alpha.is_file() and preview.is_file()
            return result
        except (OSError, ValueError, KeyError):
            return {**result, "preview_available": False,
                    "status": "PREVIEW_NOT_AVAILABLE" if result["available"] else "PATH_NOT_ALLOWED"}

    def details(self, asset_id, *, scope="production"):
        state = self.repository.read_asset_context(asset_id, scope=scope)
        asset = next((row for row in state["assets"] if row["id"] == asset_id), None)
        if not asset:
            raise HTTPException(404, "资产不存在或不属于当前素材视图")
        task = next(row for row in state["tasks"] if row["id"] == asset["task_id"])
        assets = {row["id"]: row for row in state["assets"] if row["task_id"] == task["id"]}
        parent_keys = ("parent_asset_id", "parent_person_asset_id", "origin_person_asset_id", "person_asset_id", "background_asset_id", "composition_asset_id")

        def parent_ids(row):
            reference = row["legacy_reference"]
            identifiers = [reference[key] for key in parent_keys if reference.get(key)]
            if row["type"] == "person" and reference.get("source_sha256"):
                identifiers.extend(item["id"] for item in assets.values() if item["type"] == "source" and item.get("sha256") == reference["source_sha256"])
            return list(dict.fromkeys(value for value in identifiers if value != row["id"]))

        ancestor_ids, edges, pending = set(), [], [asset_id]
        while pending:
            identifier = pending.pop()
            if identifier in ancestor_ids:
                continue
            ancestor_ids.add(identifier)
            for parent in parent_ids(assets[identifier]):
                edges.append({"from_asset_id": parent, "to_asset_id": identifier, "resolved": parent in assets})
                if parent in assets:
                    pending.append(parent)
        descendants = [row for row in assets.values() if asset_id in parent_ids(row)]
        reference = asset["legacy_reference"]
        run_ids = {assets[key]["legacy_reference"]["processing_run_id"] for key in ancestor_ids if assets[key]["legacy_reference"].get("processing_run_id")}
        task_context = task["context"]
        checkpoints = [*task_context.get("download_checkpoints", []), task_context.get("download_checkpoint", {})]
        for key in ancestor_ids:
            source = assets[key]
            if source["type"] != "source" or not source.get("sha256"):
                continue
            for checkpoint in checkpoints:
                if checkpoint.get("source_asset_id") == key and checkpoint.get("sha256") == source["sha256"]:
                    run_ids.add(checkpoint.get("verification_run_id"))
            for review in task_context.get("source_watermark_reviews", []):
                evidence = review.get("evidence", {})
                if review.get("asset_id") == key and evidence.get("source_asset_id") == key and evidence.get("source_sha256") == source["sha256"]:
                    run_ids.add(evidence.get("origin_collector_run_id"))
                    run_ids.add((review.get("verification") or {}).get("verification_run_id"))
        run_ids.intersection_update(row["id"] for row in state["runs"] if row["task_id"] == task["id"])
        snapshots = [row for row in self.repository.workflows(task["id"]) if row.get("processing_run_id") in run_ids]
        context = task["context"].get("task_context", {})
        context = {key: context[key] for key in ("task_id", "project_id", "country", "keyword", "product_id", "product_images", "source_document", "source_row", "context_id") if key in context}
        return {"asset": asset, "media": self.media_status(asset), "context": context,
                "context_id": asset.get("legacy_context_id") or context.get("context_id"),
                "parent_asset_id": reference.get("parent_asset_id") or reference.get("parent_person_asset_id"),
                "version": reference.get("version"), "execution_scope": reference.get("execution_scope", "PRODUCTION" if task["execution_mode"] == "integration" else "MOCK"),
                "lineage": {"assets": [assets[key] for key in sorted(ancestor_ids)], "edges": edges, "children": descendants},
                "workflows": snapshots, "runs": [row for row in state["runs"] if row["id"] in run_ids],
                "quality": [row for row in state["quality_assessments"] if row["asset_id"] in ancestor_ids],
                "reviews": [row for row in state["reviews"] if row["asset_id"] == asset_id]}

    def allowed_path(self, value):
        path = Path(value).resolve()
        roots = (self.settings.storage_root, self.settings.legacy_tiktok_auto_root / "downloads", self.settings.legacy_video_auto_root / "output")
        if not any(path.is_relative_to(root.resolve()) for root in roots):
            raise ValueError("ASSET_PATH_OUTSIDE_AUTHORIZED_STORAGE")
        return path

    def read_path(self, value):
        path = Path(value).resolve()
        if any(path.is_relative_to(root.resolve()) for root in self.settings.readonly_asset_roots):
            return path
        return self.allowed_path(path)

    def reveal(self, asset_id, *, scope="production"):
        asset = next((row for row in self.repository.read_assets(scope=scope) if row["id"] == asset_id), None)
        if asset is None:
            raise HTTPException(404, "素材记录不存在或不属于当前视图")
        value = asset.get("external_path") or asset.get("storage_path")
        if asset.get("type") == "source_candidate" or not value:
            return {"asset_id": asset_id, "status": "UNAVAILABLE", "message": "此素材尚无本地文件；请先完成下载或生成。"}
        try:
            archived = (self.asset_archive.archive_path_for(asset)
                        if self.asset_archive is not None and asset.get("type") in {"compose", "final"} else None)
            if archived is not None:
                path = archived
                target = archived
                directory = False
                fallback = False
            else:
                path = self.read_path(value)
                target = path
                while not target.exists():
                    target = target.parent
                self.read_path(target)
                directory = target.is_dir()
                fallback = target != path
            if sys.platform == "darwin":
                command = ["open", str(target)] if directory else ["open", "-R", str(target)]
            elif sys.platform == "win32":
                command = ["explorer.exe", str(target) if directory else "/select," + str(target)]
            else:
                target = target if directory else target.parent
                directory = True
                command = ["xdg-open", str(target)]
            subprocess.run(command, shell=False, check=True, capture_output=True, timeout=10)
        except ValueError as exc:
            raise HTTPException(403, "素材路径不属于已授权媒体目录，未打开") from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise HTTPException(409, "文件管理器无法打开此素材，请检查文件访问权限或桌面环境") from exc
        return {"asset_id": asset_id, "status": "OPENED_PARENT" if fallback else "OPENED_FOLDER" if directory else "REVEALED",
                "path": str(path), "opened_path": str(target), "file_exists": path.is_file(),
                "message": "文件已移动或不存在，已打开可访问的父目录。" if fallback else "已打开素材目录。" if directory else "已在文件管理器中选中此素材。"}

    def _verified_media(self, path, recorded):
        if not isinstance(recorded, dict):
            raise ValueError("PERSON_VERIFIED_TIMELINE_REQUIRED")
        frames, fps, duration = recorded.get("frame_count"), recorded.get("fps", 0), recorded.get("duration", 0)
        if (not isinstance(frames, int) or isinstance(frames, bool) or frames <= 0
                or not isinstance(fps, (int, float)) or not isinstance(duration, (int, float))
                or not math.isfinite(fps) or not math.isfinite(duration) or fps <= 0 or duration <= 0 or abs(duration - frames / fps) > 1 / fps):
            raise ValueError("PERSON_VERIFIED_TIMELINE_REQUIRED")
        checked = probe_media(path)
        if (any(checked[key] != recorded[key] for key in ("width", "height", "codec"))
                or abs(checked["fps"] - fps) > .001
                or recorded.get("pix_fmt") and checked.get("pix_fmt") != recorded["pix_fmt"]
                or checked.get("frame_count") is not None and checked["frame_count"] != frames):
            raise ValueError("PERSON_VERIFIED_STREAM_MISMATCH")
        for key in ("container_duration", "video_start_time"):
            if checked.get(key) is not None and recorded.get(key) is not None and abs(float(checked[key]) - float(recorded[key])) > 1 / fps:
                raise ValueError("PERSON_VERIFIED_TIMELINE_MISMATCH")
        return {**checked, "frame_count": frames, "duration": duration}

    def _person_pair(self, task, evidence, path, media, digest, *, verified_asset=None):
        path = self.read_path(path)
        reference = evidence.get("legacy_reference", {})
        person_source = evidence.get("source_system")
        if person_source not in JIANYING_PERSON_SOURCES:
            raise ValueError("JIANYING_PERSON_IMPORT_REQUIRED")
        if verified_asset is not None:
            registered = next((row for row in self.repository.state()["assets"] if row["id"] == verified_asset.get("id")), None)
            if (registered != verified_asset or verified_asset["registry_status"] != "registered" or verified_asset["type"] != "person"
                    or verified_asset["task_id"] != task["id"] or verified_asset["legacy_reference"] != reference
                    or reference.get("full_decode_verified") is not True or verified_asset["sha256"] != digest
                    or self.read_path(verified_asset["external_path"] or verified_asset["storage_path"]) != path
                    or file_hash(self.read_path(reference["manifest_path"])) != reference.get("manifest_sha256")):
                raise ValueError("PERSON_VERIFIED_REGISTRATION_REQUIRED")
        if not reference.get("alpha_path"):
            raise ValueError("PERSON_ALPHA_REQUIRED")
        alpha = self.read_path(reference["alpha_path"])
        if alpha == path:
            raise ValueError("PERSON_ALPHA_MUST_BE_INDEPENDENT_MASK")
        alpha_digest = file_hash(alpha)
        if reference.get("alpha_sha256") and reference["alpha_sha256"] != alpha_digest:
            raise ValueError("PERSON_ALPHA_HASH_MISMATCH")
        alpha_media = self._verified_media(alpha, reference["alpha_metadata"]) if verified_asset is not None else probe_media(alpha, count_frames=True)
        if (any(alpha_media[key] != media[key] for key in ("width", "height"))
                or abs(alpha_media["fps"]-media["fps"]) > .001
                or abs(alpha_media["duration"]-media["duration"]) > 1/media["fps"]):
            raise ValueError("PERSON_ALPHA_ALIGNMENT_MISMATCH")
        if any(not isinstance(item.get("frame_count"), int) or item["frame_count"] <= 0 for item in (media, alpha_media)):
            raise ValueError("PERSON_FRAME_COUNT_REQUIRED")
        if alpha_media["frame_count"] != media["frame_count"]:
            raise ValueError("PERSON_ALPHA_ALIGNMENT_MISMATCH")
        if reference.get("alpha_sha256") != alpha_digest:
            raise ValueError("PERSON_ALPHA_HASH_MISMATCH")
        if not reference.get("manifest_path"):
            raise ValueError("PERSON_MANIFEST_REQUIRED")
        manifest_path = self.read_path(reference["manifest_path"])
        roots = (self.settings.storage_root, *self.settings.readonly_asset_roots)
        if not all(any(item.is_relative_to(root.resolve()) for root in roots) for item in (path, alpha, manifest_path)):
            raise ValueError("PERSON_OUTPUT_OUTSIDE_FACTORY")
        try:
            manifest = json.loads(manifest_path.read_text())
        except (OSError, ValueError) as exc:
            raise ValueError("PERSON_MANIFEST_INVALID") from exc
        if not isinstance(manifest, dict):
            raise ValueError("PERSON_MANIFEST_INVALID")
        if (manifest.get("schema") != "factory.foreground.v1"
                or manifest.get("status") != "READY"
                or manifest.get("full_decode_verified") is not True):
            raise ValueError("PERSON_FULL_DECODE_EVIDENCE_REQUIRED")
        if any(scope not in {None, "PRODUCTION"}
               for scope in (manifest.get("execution_scope"), reference.get("execution_scope"))):
            raise ValueError("PERSON_LEGACY_SCOPE_RETIRED")
        if (manifest.get("task_id") != task["id"]
                or manifest.get("context_id") != task["context"]["task_context"]["context_id"]):
            raise ValueError("PERSON_CONTEXT_MISMATCH")
        if reference.get("alpha_mode") != "straight" or manifest.get("alpha_mode") != "straight":
            raise ValueError("PERSON_ALPHA_MODE_INVALID")
        if not isinstance(manifest.get("precision"), dict) or not all(isinstance(manifest["precision"].get(key), str) and manifest["precision"][key].strip() for key in ("RGB", "Alpha")):
            raise ValueError("PERSON_PRECISION_EVIDENCE_REQUIRED")
        if "uncomposited" not in str(manifest.get("rgb_source", "")):
            raise ValueError("PERSON_UNCOMPOSITED_RGB_REQUIRED")
        if media["codec"] != "ffv1" or not str(media.get("pix_fmt", "")).startswith(("rgb", "bgr", "gbr")) or alpha_media["codec"] != "ffv1" or alpha_media.get("pix_fmt") != "gray16le":
            raise ValueError("PERSON_LOSSLESS_RGB_ALPHA_REQUIRED")
        for recorded, actual in ((manifest.get("media", {}), media), (manifest.get("rgb_media", {}), media), (manifest.get("alpha_media", {}), alpha_media)):
            if not isinstance(recorded, dict) or any(recorded.get(key) != actual[key] for key in ("width", "height", "frame_count")) or abs(float(recorded.get("fps", 0))-actual["fps"]) > .001:
                raise ValueError("PERSON_MANIFEST_ALIGNMENT_MISMATCH")
        if manifest.get("rgb_sha256") != digest or manifest.get("alpha_sha256") != alpha_digest:
            raise ValueError("PERSON_MANIFEST_HASH_MISMATCH")
        if path != manifest_path.parent / "RGB.mkv" or alpha != manifest_path.parent / "Alpha.mkv":
            raise ValueError("PERSON_MANIFEST_PATH_MISMATCH")
        video_fusion_proof = reference.get("videofusion_handoff")
        video_fusion_import = person_source == "VideoFusionStudio"
        if video_fusion_import:
            proof_hashes = ("packet_sha256", "source_sha256", "input_rgb_sha256", "input_alpha_sha256",
                            "registered_rgb_sha256", "registered_alpha_sha256", "rgba_sha256")
            source_kind = source_admission_kind(video_fusion_proof) if isinstance(video_fusion_proof, dict) else None
            automatic_handoff = automatic_handoff_evidence_valid(
                video_fusion_proof,
                source_sha256=reference.get("source_sha256"),
                rgb_sha256=digest,
                alpha_sha256=alpha_digest,
            )
            if (not isinstance(video_fusion_proof, dict)
                    or (video_fusion_proof.get("schema") != "videofusion.person-approved.v1" and not automatic_handoff)
                    or manifest.get("videofusion_handoff") != video_fusion_proof
                    or manifest.get("workflow_source") != "videofusion_studio"
                    or manifest.get("handoff_id") != video_fusion_proof.get("handoff_id")
                    or reference.get("source_asset_id") != video_fusion_proof.get("source_asset_id")
                    or reference.get("source_sha256") != video_fusion_proof.get("bound_source_sha256")
                    or reference.get("workflow_sha256") != manifest.get("workflow_sha256")
                    or video_fusion_proof.get("registered_rgb_sha256") != digest
                    or video_fusion_proof.get("registered_alpha_sha256") != alpha_digest
                    or video_fusion_proof.get("input_rgb_sha256") != manifest.get("source_sha256")
                    or video_fusion_proof.get("input_alpha_sha256") != manifest.get("alpha_source_sha256")
                    or source_kind is None
                    or any(not isinstance(video_fusion_proof.get(key), str) or len(video_fusion_proof[key]) != 64
                           or any(c not in "0123456789abcdef" for c in video_fusion_proof[key].lower()) for key in proof_hashes)):
                raise ValueError("VIDEO_FUSION_HANDOFF_EVIDENCE_MISMATCH")
            identity = "|".join((str(video_fusion_proof.get("context_id") or ""),
                                 str(video_fusion_proof.get("video_id") or ""),
                                 str(video_fusion_proof.get("source_sha256") or "")))
            if hashlib.sha256(identity.encode("utf-8")).hexdigest() != video_fusion_proof.get("handoff_id"):
                raise ValueError("VIDEO_FUSION_HANDOFF_IDENTITY_MISMATCH")
            bound_source_id = video_fusion_proof.get("source_asset_id")
            current_state = self.repository.state()
            bound_source = next((row for row in current_state.get("assets", [])
                                 if row.get("id") == bound_source_id and row.get("task_id") == task["id"]
                                 and row.get("type") == "source" and row.get("registry_status") == "registered"), None)
            if (not bound_source or bound_source.get("sha256") != video_fusion_proof.get("bound_source_sha256")
                    or source_kind == "operator" and not operator_source_adopted(task, bound_source)
                    or source_kind == "factory-watermark"
                    and not factory_watermark_source_approved(current_state, task, bound_source, video_fusion_proof)
                    or source_kind == "factory-operator"
                    and not factory_operator_source_adopted(task, bound_source, video_fusion_proof)
                    or manifest.get("bound_source_asset_id") != bound_source_id
                    or manifest.get("bound_source_sha256") != bound_source.get("sha256")
                    or file_hash(self.read_path(manifest.get("bound_source_path", ""))) != bound_source.get("sha256")):
                raise ValueError("VIDEO_FUSION_BOUND_SOURCE_MISMATCH")
        elif person_source == "VideoFusionPersonImport":
            if (manifest.get("workflow_source") != "jianying_export_import"
                    or reference.get("jianying_export_import") is not True):
                raise ValueError("JIANYING_EXPORT_IMPORT_EVIDENCE_REQUIRED")
            if reference.get("source_sha256") != manifest.get("source_sha256") or reference.get("workflow_sha256") != manifest.get("workflow_sha256"):
                raise ValueError("PERSON_INPUT_EVIDENCE_MISMATCH")
            if not reference.get("source_sha256") or not reference.get("workflow_sha256"):
                raise ValueError("PERSON_INPUT_EVIDENCE_REQUIRED")
        else:
            raise ValueError("JIANYING_PERSON_IMPORT_REQUIRED")
        source = self.read_path(manifest["source_path"])
        if file_hash(source) != manifest["source_sha256"]:
            raise ValueError("PERSON_SOURCE_HASH_MISMATCH")
        reference = {**reference, "alpha_sha256": alpha_digest, "alpha_metadata": alpha_media,
                     "manifest_sha256": file_hash(manifest_path), "full_decode_verified": True,
                     "precision": manifest["precision"]}
        channels = ["black"]+[channel for channel in ("white", "bright", "source", "alpha_overlay")
                              if any(row.get("background") == channel for row in manifest.get("previews", []))]
        for channel in channels:
            self._person_preview(reference, manifest, manifest_path, channel, media, reuse_verified=verified_asset is not None)
        reference["preview_channels"] = channels
        return {**evidence, "legacy_reference": reference}

    def _person_preview(self, reference, manifest, manifest_path, channel, person_media, *, reuse_verified=False):
        row = next((item for item in manifest.get("previews", []) if item.get("background") == channel), None)
        if row:
            path = self.read_path(manifest_path.parent / row["filename"])
            digest = row.get("sha256")
            if row.get("full_decode_verified") is not True:
                raise ValueError("PERSON_PREVIEW_DECODE_EVIDENCE_REQUIRED")
            if channel == "black" and (Path(reference.get("preview_path", "")).resolve() != path or reference.get("preview_sha256") != digest):
                raise ValueError("PERSON_PREVIEW_REFERENCE_MISMATCH")
        elif channel == "black" and reference.get("preview_path"):
            path, digest = self.read_path(reference["preview_path"]), reference.get("preview_sha256")
        else:
            raise ValueError("PERSON_PREVIEW_CHANNEL_NOT_FOUND")
        if path.parent != manifest_path.parent or path.suffix.lower() != ".mp4" or not digest or file_hash(path) != digest:
            raise ValueError("PERSON_PREVIEW_HASH_OR_PATH_MISMATCH")
        preview_media = row.get("media") if row else None
        expected_preview = preview_media or {**{key: person_media[key] for key in ("width", "height", "fps", "frame_count", "duration")}, "codec": "h264", "pix_fmt": "yuv420p"}
        checked = self._verified_media(path, expected_preview) if reuse_verified else probe_media(path, count_frames=True)
        if checked["codec"] != "h264" or checked["frame_count"] != person_media["frame_count"] or abs(checked["fps"]-person_media["fps"]) > .001:
            raise ValueError("PERSON_PREVIEW_ALIGNMENT_MISMATCH")
        return path, "video/mp4"

    def register(self, task, evidence, kind, run_id, *, prompt_id=None, person=None, background=None):
        reference = evidence.get("legacy_reference", {})
        if reference.get("execution_scope") not in {None, "PRODUCTION"}:
            raise ValueError("PERSON_LEGACY_SCOPE_RETIRED")
        if kind == "person" and evidence.get("source_system") not in JIANYING_PERSON_SOURCES:
            raise ValueError("JIANYING_PERSON_IMPORT_REQUIRED")
        parent = next((row for row in self.repository.state()["assets"] if row["id"] == reference.get("parent_person_asset_id")), None) if kind == "person" and reference.get("parent_person_asset_id") else None
        reused_readonly_rgb = False
        try:
            path = self.allowed_path(evidence["path"])
        except ValueError:
            if (not parent or task["execution_mode"] != "integration" or parent["task_id"] != task["id"]
                    or parent["type"] != "person" or parent["registry_status"] != "registered"
                    or parent.get("source_system") not in JIANYING_PERSON_SOURCES
                    or parent["legacy_reference"].get("full_decode_verified") is not True
                    or parent["legacy_reference"].get("execution_scope") not in {None, "PRODUCTION"}
                    or reference.get("execution_scope") not in {None, "PRODUCTION"}):
                raise
            path = self.read_path(evidence["path"])
            if path != self.read_path(parent["storage_path"]) or path.stat().st_size != parent["size"]:
                raise ValueError("PERSON_PARENT_RGB_IDENTITY_MISMATCH")
            for key in ("alpha_path", "manifest_path", "preview_path"):
                output = self.allowed_path(reference[key])
                if not output.is_relative_to(self.settings.storage_root.resolve()):
                    raise ValueError("PERSON_REVISION_OUTPUT_OUTSIDE_FACTORY")
            reused_readonly_rgb = True
        digest = file_hash(path)
        if evidence.get("sha256") and evidence["sha256"] != digest:
            raise ValueError("ASSET_HASH_MISMATCH")
        if reused_readonly_rgb and parent["sha256"] != digest:
            raise ValueError("PERSON_PARENT_RGB_IDENTITY_MISMATCH")
        if (parent and task["execution_mode"] == "integration" and parent["task_id"] == task["id"] and parent["type"] == "person"
                and parent["registry_status"] == "registered" and parent.get("source_system") in JIANYING_PERSON_SOURCES
                and parent["legacy_reference"].get("full_decode_verified") is True
                and parent["legacy_reference"].get("execution_scope") in {None, "PRODUCTION"}
                and reference.get("execution_scope") in {None, "PRODUCTION"}
                and Path(parent["storage_path"]).resolve() == path and parent["sha256"] == digest and parent["size"] == path.stat().st_size
                and isinstance(parent["probe_metadata"].get("frame_count"), int) and parent["probe_metadata"]["frame_count"] > 0
                and all(parent["probe_metadata"].get(key) == parent[key] for key in ("width", "height", "fps", "duration", "codec"))):
            media = dict(parent["probe_metadata"])
        else:
            media = probe_media(path, count_frames=kind == "person")
        if kind != "background" and (media["duration"] <= 0 or media["fps"] <= 0):
            raise ValueError("VIDEO_METADATA_INCOMPLETE")
        if kind == "person":
            evidence = self._person_pair(task, evidence, path, media, digest)
        state = self.repository.state()
        reference = evidence.get("legacy_reference", {})
        existing = next((asset for asset in state["assets"] if asset["registry_status"] == "registered" and asset["task_id"] == task["id"] and asset["type"] == kind
                         and asset.get("sha256") == digest and asset.get("legacy_reference", {}).get("prompt_id") == prompt_id
                         and all(asset.get("legacy_reference", {}).get(key) == reference.get(key) for key in ("alpha_sha256", "factory_fingerprint", "manifest_sha256"))
                         and asset.get("legacy_reference", {}).get("person_asset_id") == (person["id"] if person else None)
                         and asset.get("legacy_reference", {}).get("background_asset_id") == (background["id"] if background else None)), None)
        if existing:
            return existing
        identifier = new_id("ast")
        version = self.repository.next_asset_version(task["id"], kind)
        reference = {**evidence.get("legacy_reference", {}), "processing_run_id": run_id, "version": version,
                     "prompt_id": prompt_id, "person_asset_id": person["id"] if person else None,
                     "background_asset_id": background["id"] if background else None}
        asset = {"id": identifier, "task_id": task["id"], "type": kind,
                 "asset_type": {"source": "SOURCE_VIDEO", "person": "PERSON_VIDEO", "background": "BACKGROUND_IMAGE", "compose": "COMPOSITION_VIDEO", "final": "FINAL_VIDEO"}[kind],
                 "name": path.name, "thumbnail": "", **{key: media[key] for key in ("width", "height", "fps", "duration", "codec")},
                 "country": task["country"], "keyword": task["keyword"], "status": "READY", "storage_path": str(path),
                 "external_path": str(path), "created_at": now(), "sha256": digest, "size": path.stat().st_size,
                 "mime_type": mimetypes.guess_type(path.name)[0] or "application/octet-stream", "source_system": evidence.get("source_system", "Factory"),
                 "registry_status": "registered", "legacy_context_id": task["context"]["task_context"]["context_id"],
                 "legacy_video_id": task.get("collector_result", {}).get("video_id"),
                 "legacy_reference": reference, "probe_metadata": media}
        return self.repository.register_real_asset(asset, task)

    def preview(self, asset_id, channel="black"):
        asset = self.repository.read_asset(asset_id)
        if not asset or asset.get("registry_status") != "registered":
            raise HTTPException(404, "该记录没有已验证的预览")
        if asset["type"] != "person":
            return self._content(asset)
        if channel not in {"black", "white", "bright", "source", "alpha_overlay", "alpha"}:
            raise HTTPException(400, "不支持的预览通道")
        try:
            reference = asset["legacy_reference"]
            manifest_path = self.read_path(reference["manifest_path"])
            if file_hash(manifest_path) != reference.get("manifest_sha256"):
                raise ValueError("PERSON_MANIFEST_HASH_MISMATCH")
            manifest = json.loads(manifest_path.read_text())
            if channel == "alpha":
                return self._alpha_preview(asset, reference, manifest, manifest_path)
            return self._person_preview(reference, manifest, manifest_path, channel, asset["probe_metadata"])
        except (KeyError, OSError, ValueError, subprocess.SubprocessError):
            raise HTTPException(404, "PERSON_PREVIEW_NOT_VERIFIED：该通道缺失、文件变化或未通过真实媒体校验") from None

    def _alpha_preview(self, asset, reference, manifest, manifest_path):
        alpha = self.read_path(reference["alpha_path"])
        roots = (self.settings.storage_root, *self.settings.readonly_asset_roots)
        if (not any(alpha.is_relative_to(root.resolve()) for root in roots)
                or reference.get("alpha_sha256") != manifest.get("alpha_sha256")
                or manifest.get("rgb_sha256") != asset["sha256"]
                or file_hash(alpha) != reference["alpha_sha256"]):
            raise ValueError("PERSON_ALPHA_HASH_MISMATCH")
        worker = Path(__file__).with_name("legacy") / "alpha_preview_worker.py"
        helper = Path(__file__).with_name("media_contract.py")
        media = asset["probe_metadata"]
        inputs = {"asset_id": asset["id"], "alpha_path": str(alpha), "alpha_sha256": reference["alpha_sha256"],
                  "manifest_path": str(manifest_path), "manifest_sha256": reference["manifest_sha256"],
                  "media": {key: media[key] for key in ("width", "height", "fps", "frame_count")},
                  "worker_sha256": file_hash(worker), "helper_sha256": file_hash(helper)}
        identity = hashlib.sha256(json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        directory = self.allowed_path(self.settings.storage_root / "diagnostic_previews" / identity)
        if not directory.is_relative_to(self.settings.storage_root.resolve()):
            raise ValueError("ALPHA_PREVIEW_CACHE_OUTSIDE_FACTORY")
        result_path = self.allowed_path(directory / "preview.json")
        if result_path.parent != directory:
            raise ValueError("ALPHA_PREVIEW_CACHE_OUTSIDE_FACTORY")
        with self.alpha_preview_lock:
            if not result_path.is_file():
                attempt = self.allowed_path(directory / "runs" / uuid4().hex)
                if attempt.parent != directory / "runs":
                    raise ValueError("ALPHA_PREVIEW_CACHE_OUTSIDE_FACTORY")
                attempt.mkdir(parents=True)
                request_path = attempt / "request.json"
                request_path.write_text(json.dumps({"inputs": inputs, "storage_root": str(self.settings.storage_root.resolve()),
                                                   "readonly_asset_roots": [str(root.resolve()) for root in self.settings.readonly_asset_roots],
                                                   "output_path": str(attempt / "Alpha.mp4")}), encoding="utf-8")
                process = ProcessRunner().run([str(self.settings.quality_python), "-B", str(worker),
                    "--request", str(request_path), "--result", str(result_path)],
                    cwd=Path(__file__).resolve().parents[2], log_dir=attempt / "logs", timeout_s=600)
                if process.exit_code or process.timed_out or process.cancelled or not result_path.is_file():
                    raise ValueError("PERSON_ALPHA_PREVIEW_GENERATION_FAILED")
            result = json.loads(result_path.read_text())
            if (not isinstance(result, dict) or result.get("schema") != "factory.alpha-preview.v1" or result.get("inputs") != inputs
                    or result.get("status") != "READY" or result.get("full_decode_verified") is not True
                    or result.get("diagnostic_only") is not True or result.get("cutout_inference_executions") != 0
                    or file_hash(alpha) != inputs["alpha_sha256"] or file_hash(manifest_path) != inputs["manifest_sha256"]):
                raise ValueError("PERSON_ALPHA_PREVIEW_EVIDENCE_MISMATCH")
            path = self.allowed_path(result["path"])
            if not path.is_relative_to(directory) or path.suffix.lower() != ".mp4" or file_hash(path) != result.get("sha256"):
                raise ValueError("PERSON_ALPHA_PREVIEW_HASH_OR_PATH_MISMATCH")
            checked = probe_media(path, count_frames=True)
            if (checked["codec"] != "h264" or any(checked[key] != media[key] for key in ("width", "height", "frame_count"))
                    or abs(checked["fps"] - media["fps"]) > .001):
                raise ValueError("PERSON_ALPHA_PREVIEW_ALIGNMENT_MISMATCH")
            return path, "video/mp4"

    def content(self, asset_id):
        return self._content(self.repository.read_asset(asset_id))

    def _content(self, asset):
        if not asset or asset["registry_status"] != "registered" or asset["type"] == "source_candidate":
            raise HTTPException(404, "该记录没有已验证的媒体文件")
        try:
            path = self.read_path(asset["external_path"] or asset["storage_path"])
            if not path.is_file() or path.stat().st_size != asset["size"]:
                raise ValueError("OUTPUT_NOT_FOUND")
            return path, asset["mime_type"]
        except (OSError, ValueError):
            raise HTTPException(404, "OUTPUT_NOT_FOUND：已登记的原文件缺失或发生变化") from None
