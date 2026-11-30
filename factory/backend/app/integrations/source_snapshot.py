"""Immutable Factory copies of already verified collector downloads.

This module never contacts VidBee or queues a download.  The original collector
receipt remains the authority for the external completed/full-decode claim.
"""
import copy
import hashlib
import json
import os
import re
import stat
import tempfile
from pathlib import Path
from datetime import datetime, timezone


SCHEMA = "factory.source-snapshot.v1"
MEDIA_SUFFIXES = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}


class SourceSnapshotError(ValueError):
    pass


def _hash(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _identity(path):
    s = path.stat()
    if not stat.S_ISREG(s.st_mode):
        raise SourceSnapshotError("SOURCE_SNAPSHOT_NOT_REGULAR")
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns


def _under(path, root):
    path, root = Path(path).absolute(), Path(root).absolute()
    if not path.is_relative_to(root) or path == root or ".." in path.parts:
        raise SourceSnapshotError("SOURCE_SNAPSHOT_PATH_INVALID")
    if any(part.is_symlink() for part in [path, *path.parents] if part.is_relative_to(root)):
        raise SourceSnapshotError("SOURCE_SNAPSHOT_SYMLINK")
    if not path.resolve().is_relative_to(root.resolve()):
        raise SourceSnapshotError("SOURCE_SNAPSHOT_PATH_INVALID")
    return path


def _task_root(settings, task):
    for key in ("project_id", "id"):
        if not isinstance(task.get(key), str) or not re.fullmatch(r"[A-Za-z0-9_-]+", task[key]):
            raise SourceSnapshotError("SOURCE_SNAPSHOT_TASK_INVALID")
    return _under(Path(settings.storage_root) / "projects" / task["project_id"] / "tasks" / task["id"], settings.storage_root)


def _result_path(settings, task, run_id):
    if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", run_id):
        raise SourceSnapshotError("SOURCE_SNAPSHOT_RUN_INVALID")
    return _under(_task_root(settings, task) / "metadata" / run_id / "collector-result.json", settings.storage_root)


def _matching_result(task, result, original, metadata):
    context = task.get("context", {}).get("task_context", {})
    if (any(original.get(k) != v for k, v in context.items() if v is not None)
            or any(original.get(k) != result.get(k) for k in ("video_id", "video_url", "context_id", "legacy_vidbee_task_id"))
            or original.get("download_status") != "completed" or original.get("error_code")):
        raise SourceSnapshotError("SOURCE_SNAPSHOT_RESULT_IDENTITY")
    recorded = original.get("source_asset_metadata") or {}
    if (recorded.get("verified") is not True or recorded.get("full_decode_verified") is not True
            or any(recorded.get(k) != metadata.get(k) for k in ("path", "sha256", "file_size", "mtime_ns"))
            or recorded.get("download_verification", {}).get("status") != "completed"
            or recorded.get("download_verification", {}).get("task_id") != result.get("legacy_vidbee_task_id")):
        raise SourceSnapshotError("SOURCE_SNAPSHOT_RESULT_EVIDENCE")


def _commit_bytes(target, content):
    """Create once, without replacing an existing path or symlink."""
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".snapshot-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            os.link(temporary, target)
        except FileExistsError:
            if target.is_symlink():
                raise SourceSnapshotError("SOURCE_SNAPSHOT_EXISTING_PROOF_CHANGED")
            existing = json.loads(target.read_text())
            proposed = json.loads(content)
            proposed["copied_at"] = existing.get("copied_at")
            if existing != proposed or not existing.get("copied_at"):
                raise SourceSnapshotError("SOURCE_SNAPSHOT_EXISTING_PROOF_CHANGED")
        finally:
            temporary.unlink(missing_ok=True)


def freeze_source(settings, task, run_id, result):
    """Copy a verified external source before its shared filename can be reused."""
    metadata = copy.deepcopy(result.get("source_asset_metadata"))
    if metadata is None:
        return None
    origin = _under(metadata["path"], Path(settings.legacy_tiktok_auto_root) / "downloads")
    digest = metadata.get("sha256")
    if (not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
            or metadata.get("verified") is not True or metadata.get("full_decode_verified") is not True
            or origin.suffix.lower() not in MEDIA_SUFFIXES):
        raise SourceSnapshotError("SOURCE_SNAPSHOT_VERIFICATION_REQUIRED")
    origin_before = _identity(origin)
    if (origin_before[2] != metadata.get("file_size") or origin_before[3] != metadata.get("mtime_ns")
            or _hash(origin) != digest):
        raise SourceSnapshotError("SOURCE_SNAPSHOT_ORIGIN_CHANGED")
    result_path = _result_path(settings, task, run_id)
    original = json.loads(result_path.read_text())
    _matching_result(task, result, original, metadata)
    target = _under(_task_root(settings, task) / "source" / digest / ("Original" + origin.suffix.lower()), settings.storage_root)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if _hash(target) != digest or target.stat().st_size != origin_before[2]:
            raise SourceSnapshotError("SOURCE_SNAPSHOT_EXISTING_MEDIA_CHANGED")
    else:
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".source-", delete=False) as output:
            temporary = Path(output.name)
            try:
                with origin.open("rb") as source:
                    for block in iter(lambda: source.read(1024 * 1024), b""):
                        output.write(block)
                output.flush()
                os.fsync(output.fileno())
                if (_identity(origin) != origin_before or _hash(origin) != digest or _hash(temporary) != digest
                        or temporary.stat().st_size != origin_before[2]):
                    raise SourceSnapshotError("SOURCE_SNAPSHOT_COPY_CHANGED")
                os.utime(temporary, ns=(origin_before[3], origin_before[3]))
                os.chmod(temporary, 0o444)
                try:
                    os.link(temporary, target)
                except FileExistsError:
                    if target.is_symlink() or _hash(target) != digest:
                        raise SourceSnapshotError("SOURCE_SNAPSHOT_EXISTING_MEDIA_CHANGED")
            finally:
                temporary.unlink(missing_ok=True)
    if _identity(origin) != origin_before or _hash(origin) != digest or _hash(target) != digest:
        raise SourceSnapshotError("SOURCE_SNAPSHOT_COPY_CHANGED")
    proof = {"schema": SCHEMA, "operation": "COPY_FROM_VERIFIED_SOURCE", "task_id": task["id"],
        "project_id": task["project_id"], "video_id": result["video_id"], "video_url": result["video_url"],
        "context_id": result["context_id"], "legacy_vidbee_task_id": result["legacy_vidbee_task_id"],
        "origin_collector_run_id": run_id, "origin_result_path": str(result_path), "origin_result_sha256": _hash(result_path),
        "origin_metadata": metadata, "snapshot_path": str(target), "sha256": digest, "file_size": origin_before[2],
        "full_decode_verified": True, "new_download_submission_count": 0, "paid_requests": 0}
    proof_path = result_path.with_name("source-snapshot.json")
    proof["copied_at"] = (json.loads(proof_path.read_text()).get("copied_at") if proof_path.is_file()
        else datetime.now(timezone.utc).isoformat())
    _commit_bytes(proof_path, json.dumps(proof, ensure_ascii=False, sort_keys=True, indent=2).encode())
    return {**metadata, "path": str(target), "mtime_ns": target.stat().st_mtime_ns,
        "source_snapshot": {"path": str(proof_path), "sha256": _hash(proof_path)}}


def verify_legacy_source(settings, source):
    """A new receipt must never revive a missing or overwritten legacy asset."""
    metadata = source.get("probe_metadata", {})
    path = _under(source.get("external_path") or source["storage_path"], Path(settings.legacy_tiktok_auto_root) / "downloads")
    if not path.is_file():
        raise SourceSnapshotError("SOURCE_SNAPSHOT_LEGACY_SOURCE_CHANGED")
    before = _identity(path)
    if (metadata.get("verified") is not True or metadata.get("full_decode_verified") is not True
            or Path(metadata.get("path", "")).absolute() != path
            or metadata.get("sha256") != source.get("sha256") or metadata.get("file_size") != source.get("size")
            or before[2] != source.get("size") or before[3] != metadata.get("mtime_ns")
            or _hash(path) != source.get("sha256") or _identity(path) != before):
        raise SourceSnapshotError("SOURCE_SNAPSHOT_LEGACY_SOURCE_CHANGED")
    return copy.deepcopy(metadata)


def is_snapshot(source):
    return bool(source.get("probe_metadata", {}).get("source_snapshot"))


def verify_snapshot(settings, task, source, runs):
    """Verify the immutable copy and its original successful external receipt."""
    metadata = source.get("probe_metadata", {})
    receipt = metadata.get("source_snapshot") or {}
    proof_path = _under(receipt["path"], settings.storage_root)
    if _hash(proof_path) != receipt.get("sha256"):
        raise SourceSnapshotError("SOURCE_SNAPSHOT_PROOF_CHANGED")
    proof = json.loads(proof_path.read_text())
    run_id = proof.get("origin_collector_run_id")
    result_path = _result_path(settings, task, run_id)
    if (proof_path != result_path.with_name("source-snapshot.json") or proof.get("schema") != SCHEMA
            or proof.get("operation") != "COPY_FROM_VERIFIED_SOURCE" or proof.get("task_id") != task["id"]
            or proof.get("project_id") != task["project_id"] or proof.get("video_id") != source.get("legacy_video_id")
            or proof.get("context_id") != source.get("legacy_context_id")
            or proof.get("video_url") != source.get("source_url")
            or proof.get("sha256") != source.get("sha256") or proof.get("file_size") != source.get("size")
            or proof.get("origin_result_path") != str(result_path) or _hash(result_path) != proof.get("origin_result_sha256")):
        raise SourceSnapshotError("SOURCE_SNAPSHOT_IDENTITY_CHANGED")
    run = next((r for r in runs if r["id"] == run_id and r["task_id"] == task["id"]), None)
    if (not run or run.get("provider") != "LegacyCollectorAdapter" or run.get("status") != "success"
            or run.get("exit_code") != 0 or not run.get("pid")):
        raise SourceSnapshotError("SOURCE_SNAPSHOT_ORIGIN_RUN_NOT_SUCCESSFUL")
    original = json.loads(result_path.read_text())
    _matching_result(task, task["collector_result"], original, proof["origin_metadata"])
    origin = _under(proof["origin_metadata"]["path"], Path(settings.legacy_tiktok_auto_root) / "downloads")
    target = _under(_task_root(settings, task) / "source" / source["sha256"] / ("Original" + origin.suffix.lower()), settings.storage_root)
    path = _under(source.get("external_path") or source["storage_path"], settings.storage_root)
    if (path != target or proof.get("snapshot_path") != str(target) or metadata.get("path") != str(target)
            or proof.get("full_decode_verified") is not True or metadata.get("full_decode_verified") is not True
            or path.stat().st_size != source.get("size") or path.stat().st_mtime_ns != metadata.get("mtime_ns")
            or _hash(path) != source["sha256"]):
        raise SourceSnapshotError("SOURCE_SNAPSHOT_MEDIA_CHANGED")
    return {"run": run, "result_path": str(result_path), "result_sha256": proof["origin_result_sha256"],
        "snapshot_proof_path": str(proof_path), "snapshot_proof_sha256": receipt["sha256"], "proof": proof}


def snapshot_result(settings, task, source, runs):
    verified = verify_snapshot(settings, task, source, runs)
    return {"status": "READY", "asset": copy.deepcopy(source["probe_metadata"]),
        "verification_scope": "IMMUTABLE_SOURCE_COPY", "operation": "verify_frozen_source",
        "source_asset_id": source["id"], "origin_collector_run_id": verified["run"]["id"],
        "origin_result_sha256": verified["result_sha256"], "snapshot_proof_sha256": verified["snapshot_proof_sha256"],
        "external_request_submitted": False, "download_submission_count": 0, "paid_requests": 0}
